"""Unified content-eligibility gate for crisis isolation (design §1.1).

One evaluation mechanism for every ordinary data path — recent-letter
excerpts, memory recall, distillation input, persona_summary — instead
of each call site re-implementing its own crisis filter. The crisis
detector in crisis.py remains the detection source; this module records the
verdict, versions it, tracks derivation lineage, and answers
"may this content enter an ordinary path?" fail-closed.

Tables (created by database.init_db via ensure_tables, and lazily
ensured here so a pre-existing DB gains them without a migration):

- content_eligibility(source_id, source_type, risk_class,
  eligibility, reason_code, policy_version, eligibility_version,
  evaluated_at), PK (source_id, source_type). eligibility is
  eligible | ineligible | pending. eligibility_version starts at 1
  and increments on every explicit set_eligibility and on every
  evaluation-driven tightening, so a derived-generation task can
  snapshot the versions it read and publish_derived can reject the
  publish if any source changed underneath it (TOCTOU).
- content_lineage(derived_id, derived_type, source_id, source_type,
  created_at), PK over all four id/type columns (no duplicate
  edges). A derived object may have many sources and may itself be
  a source: a DAG, cycles rejected. Edge writes run under
  BEGIN IMMEDIATE with the cycle check in the same transaction, so
  two concurrent writers cannot each pass the check and jointly
  close a cycle (A->B plus B->A).

Ids are stored as TEXT: letters/memories have integer ids, a
persona_summary is identified by "device_id:character_id"
(persona_summary_id). Callers may pass int or str; both normalize
to str.

Semantics worth knowing:

- Fail-closed everywhere. is_eligible is True only for an explicit
  eligible record whose lineage sources are (transitively) eligible.
  Pending, missing record, missing/pending source, or any evaluation
  failure (exception, DB error) is NOT eligible. Legacy rows with no
  record become eligible only by being evaluated first
  (evaluate_letter / evaluate_text, which the context and evolution
  filters do) — never by default.
- Evaluation only tightens, never loosens. If crisis content is
  detected, an eligible/pending record becomes ineligible (version
  bump + descendant cascade). A clean re-evaluation never overrides
  a manual pending/ineligible record; restoring eligibility is an
  explicit set_eligibility decision.
- set_eligibility always bumps eligibility_version, even when the
  value is unchanged: it is an explicit re-determination, and any
  in-flight publish snapshot taken before it must not silently
  remain valid. Setting ineligible cascades to all lineage
  descendants in the same transaction.
- Derived eligibility is the strictest of its sources: any
  ineligible source -> ineligible; else any pending/missing source
  -> pending; else eligible. No recorded sources -> pending (a
  derived object with unverifiable provenance must not publish).
  is_eligible additionally requires the object's own record to be
  eligible, so a published-then-source-invalidated object is
  excluded at read time even if descendant invalidation has not
  run yet — downstream reads never rely solely on the async cascade.
- publish_derived is the only pending -> eligible transition for
  derived objects: lineage sources must all be effectively
  eligible AND their current eligibility_versions must match the
  snapshot captured when generation started. A version mismatch
  (source changed during generation, even if still eligible)
  rejects the publish; the caller regenerates or retries with a
  fresh snapshot instead of publishing against stale state.
"""
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from . import crisis, database

POLICY_VERSION = 1

ELIGIBLE = "eligible"
INELIGIBLE = "ineligible"
PENDING = "pending"
_ELIGIBILITIES = {ELIGIBLE, INELIGIBLE, PENDING}
_RANK = {ELIGIBLE: 0, PENDING: 1, INELIGIBLE: 2}

RISK_NONE = "none"
RISK_CRISIS = "crisis"
RISK_UNKNOWN = "unknown"

TYPE_LETTER = "letter"
TYPE_MEMORY = "memory"
TYPE_PERSONA_SUMMARY = "persona_summary"

_DDL = """
CREATE TABLE IF NOT EXISTS content_eligibility (
    source_id TEXT NOT NULL,
    source_type TEXT NOT NULL,
    risk_class TEXT NOT NULL DEFAULT 'none',
    eligibility TEXT NOT NULL DEFAULT 'pending'
        CHECK (eligibility IN ('eligible', 'ineligible', 'pending')),
    reason_code TEXT NOT NULL DEFAULT '',
    policy_version INTEGER NOT NULL DEFAULT 1,
    eligibility_version INTEGER NOT NULL DEFAULT 1,
    evaluated_at TEXT NOT NULL,
    PRIMARY KEY (source_id, source_type)
);
CREATE TABLE IF NOT EXISTS content_lineage (
    derived_id TEXT NOT NULL,
    derived_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (derived_id, derived_type, source_id, source_type)
);
CREATE INDEX IF NOT EXISTS idx_content_lineage_source
    ON content_lineage (source_id, source_type);
"""


class LineageCycleError(ValueError):
    """Adding the edge would close a cycle in the lineage DAG."""


class PublishRejected(RuntimeError):
    """A content_writer rejects the publish (e.g. a supersede CAS
    conflict inside the publish transaction): commit_lineage_and_
    publish rolls everything back and returns False instead of
    propagating, so the caller counts a publish failure and the
    job stays pending for a fresh-snapshot retry."""


def persona_summary_id(device_id: str, character_id: str) -> str:
    """Derived-object id for the per-(device, character) summary."""
    return f"{device_id}:{character_id}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm_id(value) -> str:
    if value is None or str(value) == "":
        raise ValueError("content id must be non-empty")
    return str(value)


def _norm_type(value) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("content type must be non-empty")
    return text


def _connect() -> sqlite3.Connection:
    conn = database.connect()
    # Autocommit: transactions are explicit (BEGIN / BEGIN IMMEDIATE)
    # so write serialization for lineage/publish is exactly scoped.
    conn.isolation_level = None
    # Concurrent writers queue instead of failing instantly; the
    # BEGIN IMMEDIATE holder is always a short eligibility update.
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def ensure_tables(conn: sqlite3.Connection | None = None) -> None:
    """Create the eligibility/lineage tables if missing.

    Called by database.init_db and at the top of every public
    function here (cheap IF NOT EXISTS), so both fresh and
    pre-existing databases work with no separate migration step."""
    if conn is not None:
        conn.executescript(_DDL)
        return
    own = _connect()
    try:
        own.executescript(_DDL)
    finally:
        own.close()


@contextmanager
def _write_txn(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE ... COMMIT, rollback on any failure. The
    immediate write lock serializes check-then-write sequences
    (cycle check + edge insert, snapshot check + publish)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


@contextmanager
def _read_txn(conn: sqlite3.Connection):
    """Deferred read transaction: one consistent WAL snapshot for
    multi-row eligibility reads."""
    conn.execute("BEGIN")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


# ---- row-level helpers (caller owns the transaction) ----

def _get_row(conn, source_id: str, source_type: str) -> dict | None:
    row = conn.execute(
        "SELECT source_id, source_type, risk_class, eligibility,"
        " reason_code, policy_version, eligibility_version, evaluated_at"
        " FROM content_eligibility WHERE source_id = ? AND source_type = ?",
        (source_id, source_type),
    ).fetchone()
    return dict(row) if row else None


def _sources(conn, derived_id: str, derived_type: str) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT source_id, source_type FROM content_lineage"
        " WHERE derived_id = ? AND derived_type = ?"
        " ORDER BY source_type, source_id",
        (derived_id, derived_type),
    ).fetchall()
    return [(r["source_id"], r["source_type"]) for r in rows]


def _descendants(conn, source_id: str, source_type: str) -> list[tuple[str, str]]:
    """All transitive derived objects of a source (BFS over reverse
    lineage edges), excluding the source itself."""
    seen: set[tuple[str, str]] = {(source_id, source_type)}
    out: list[tuple[str, str]] = []
    frontier = [(source_id, source_type)]
    while frontier:
        nxt: list[tuple[str, str]] = []
        for sid, stype in frontier:
            rows = conn.execute(
                "SELECT derived_id, derived_type FROM content_lineage"
                " WHERE source_id = ? AND source_type = ?",
                (sid, stype),
            ).fetchall()
            for r in rows:
                key = (r["derived_id"], r["derived_type"])
                if key not in seen:
                    seen.add(key)
                    out.append(key)
                    nxt.append(key)
        frontier = nxt
    return out


def _strictest(values) -> str:
    result = ELIGIBLE
    for value in values:
        if _RANK[value] > _RANK[result]:
            result = value
    return result


def _effective(conn, source_id: str, source_type: str,
               visited: frozenset) -> str:
    """Effective eligibility: own record, tightened by lineage
    inheritance when the object is itself derived. Missing record
    is pending (fail-closed), never eligible."""
    key = (source_id, source_type)
    if key in visited:
        # A cycle should be impossible (add_lineage_edge forbids
        # it); if data is corrupt, fail closed rather than loop.
        return PENDING
    row = _get_row(conn, source_id, source_type)
    if row is None:
        return PENDING
    own = row["eligibility"]
    if own != ELIGIBLE:
        return own
    sources = _sources(conn, source_id, source_type)
    if not sources:
        return ELIGIBLE
    return _strictest(
        _effective(conn, sid, stype, visited | {key})
        for sid, stype in sources)


def _inheritance(conn, derived_id: str, derived_type: str) -> str:
    """Strictest source eligibility; no sources -> pending."""
    sources = _sources(conn, derived_id, derived_type)
    if not sources:
        return PENDING
    visited = frozenset({(derived_id, derived_type)})
    return _strictest(
        _effective(conn, sid, stype, visited) for sid, stype in sources)


def _set_record(conn, source_id: str, source_type: str, eligibility: str,
                risk_class: str, reason_code: str,
                policy_version: int = POLICY_VERSION) -> dict:
    """Insert (version 1) or update with a version bump. Always
    bumps on update: an explicit re-determination invalidates
    publish snapshots taken against the previous version."""
    conn.execute(
        "INSERT INTO content_eligibility (source_id, source_type,"
        " risk_class, eligibility, reason_code, policy_version,"
        " eligibility_version, evaluated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, 1, ?)"
        " ON CONFLICT(source_id, source_type) DO UPDATE SET"
        " risk_class = excluded.risk_class,"
        " eligibility = excluded.eligibility,"
        " reason_code = excluded.reason_code,"
        " policy_version = excluded.policy_version,"
        " eligibility_version ="
        "     content_eligibility.eligibility_version + 1,"
        " evaluated_at = excluded.evaluated_at",
        (source_id, source_type, risk_class, eligibility, reason_code,
         policy_version, _now_iso()),
    )
    if eligibility != ELIGIBLE:
        # Batch 4 dual-review P1: a memory that stops being
        # eligible (crisis rescan, lineage invalidation,
        # deletion_pending, pending publish) must not keep a
        # stored vector. Delete in the SAME transaction as the
        # eligibility tightening, so no reader can observe
        # ineligible-but-vectorised state. Table may be absent
        # on pre-Batch-4 databases.
        # Round 2 P1: this must also cover DESCENDANT memories
        # when a lineage SOURCE tightens to pending — the
        # descendant's own record stays eligible (so restoring
        # the source restores it, publish semantics unchanged)
        # but its effective eligibility is pending, so its
        # vector must go in this same transaction.
        if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = 'memory_embeddings'").fetchone():
            memory_ids: list[int] = []
            if source_type == TYPE_MEMORY:
                try:
                    memory_ids.append(int(source_id))
                except (TypeError, ValueError):
                    pass
            for did, dtype in _descendants(conn, source_id,
                                           source_type):
                if dtype == TYPE_MEMORY:
                    try:
                        memory_ids.append(int(did))
                    except (TypeError, ValueError):
                        continue
            for memory_id in memory_ids:
                conn.execute(
                    "DELETE FROM memory_embeddings"
                    " WHERE memory_id = ?",
                    (memory_id,))
    return _get_row(conn, source_id, source_type)


def _set_if_stricter(conn, source_id: str, source_type: str, target: str,
                     risk_class: str, reason_code: str) -> bool:
    """Tighten a record to `target` if that is stricter than its
    current state (creating it if missing). Returns True if the
    record changed. Never loosens."""
    row = _get_row(conn, source_id, source_type)
    if row is not None and _RANK[row["eligibility"]] >= _RANK[target]:
        return False
    _set_record(conn, source_id, source_type, target, risk_class, reason_code)
    return True


def _invalidate_descendants_conn(conn, source_id: str, source_type: str,
                                 reason_code: str,
                                 risk_class: str = RISK_CRISIS,
                                 ) -> list[tuple[str, str]]:
    """Set every transitive descendant ineligible. Returns the
    descendants whose record actually changed."""
    changed: list[tuple[str, str]] = []
    for did, dtype in _descendants(conn, source_id, source_type):
        if _set_if_stricter(conn, did, dtype, INELIGIBLE,
                            risk_class, reason_code):
            changed.append((did, dtype))
    return changed


def _evaluate_conn(conn, source_id: str, source_type: str,
                   detected_ineligible: bool, reason_ineligible: str) -> dict:
    """Record a detection verdict. Tightens on detection (with
    descendant cascade); a clean verdict creates an eligible record
    only when none exists and never loosens a manual state."""
    row = _get_row(conn, source_id, source_type)
    if detected_ineligible:
        if row is None or row["eligibility"] != INELIGIBLE:
            record = _set_record(conn, source_id, source_type, INELIGIBLE,
                                 RISK_CRISIS, reason_ineligible)
            _invalidate_descendants_conn(
                conn, source_id, source_type, "source_invalidated")
            return record
        if row["policy_version"] != POLICY_VERSION:
            conn.execute(
                "UPDATE content_eligibility SET policy_version = ?,"
                " evaluated_at = ? WHERE source_id = ? AND source_type = ?",
                (POLICY_VERSION, _now_iso(), source_id, source_type))
            return _get_row(conn, source_id, source_type)
        return row
    if row is None:
        return _set_record(conn, source_id, source_type, ELIGIBLE,
                           RISK_NONE, "ok")
    if row["eligibility"] == ELIGIBLE and row["policy_version"] != POLICY_VERSION:
        conn.execute(
            "UPDATE content_eligibility SET policy_version = ?,"
            " evaluated_at = ? WHERE source_id = ? AND source_type = ?",
            (POLICY_VERSION, _now_iso(), source_id, source_type))
        return _get_row(conn, source_id, source_type)
    return row


# ---- evaluation (判定来源: crisis.py) ----

def evaluate_letter(letter: dict) -> dict:
    """Evaluate one letter dict ({id, direction, text}) and record
    the verdict. User letters use crisis.detect_crisis, AI letters
    crisis.is_crisis_template — exactly the detection the old per-call-site
    filters used, now recorded once with a version."""
    letter_id = _norm_id(letter.get("id"))
    text = letter.get("text") or ""
    if letter.get("direction") == "user":
        detected = crisis.detect_crisis(text)
        reason = "crisis_detected"
    else:
        detected = crisis.is_crisis_template(text)
        reason = "crisis_template"
    conn = _connect()
    try:
        ensure_tables(conn)
        with _write_txn(conn):
            return _evaluate_conn(conn, letter_id, TYPE_LETTER,
                                  detected, reason)
    finally:
        conn.close()


def evaluate_text(source_id, source_type: str, text: str | None) -> dict:
    """Evaluate stored derived text (memory / persona_summary) with
    crisis.contains_crisis_content and record the verdict."""
    sid, stype = _norm_id(source_id), _norm_type(source_type)
    detected = crisis.contains_crisis_content(text)
    conn = _connect()
    try:
        ensure_tables(conn)
        with _write_txn(conn):
            return _evaluate_conn(conn, sid, stype, detected,
                                  "crisis_content")
    finally:
        conn.close()


def _needs_write(row: dict | None, detected: bool) -> bool:
    """Mirror _evaluate_conn: would recording this verdict write?
    Used by the read-first filter path so steady-state context
    assembly (all rows evaluated, policy current) never takes the
    BEGIN IMMEDIATE write lock."""
    if row is None:
        return True
    if detected:
        return row["eligibility"] != INELIGIBLE or \
            row["policy_version"] != POLICY_VERSION
    return row["eligibility"] == ELIGIBLE and \
        row["policy_version"] != POLICY_VERSION


def _filter_eligible(items, source_type, detect):
    """Shared filter_eligible_* core. detect(item) -> (detected,
    reason). Read-first: detections run outside any transaction,
    a read snapshot decides whether any verdict needs recording;
    only then is the write lock taken (and verdicts re-checked
    inside it, since state may have moved). Fail-closed per item
    and as a whole."""
    prepared = []
    for item in items:
        try:
            item_id = _norm_id(item.get("id"))
            detected, reason = detect(item)
        except Exception:
            continue  # evaluation failure: fail closed, exclude
        prepared.append((item, item_id, detected, reason))
    conn = _connect()
    try:
        ensure_tables(conn)
        with _read_txn(conn):
            needs_write = any(
                _needs_write(_get_row(conn, item_id, source_type), detected)
                for _item, item_id, detected, _reason in prepared)
            if not needs_write:
                return [item for item, item_id, _d, _r in prepared
                        if _effective(conn, item_id, source_type,
                                      frozenset()) == ELIGIBLE]
        kept: list[dict] = []
        with _write_txn(conn):
            for item, item_id, detected, reason in prepared:
                _evaluate_conn(conn, item_id, source_type, detected, reason)
                if _effective(conn, item_id, source_type,
                              frozenset()) == ELIGIBLE:
                    kept.append(item)
        return kept
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def filter_eligible_letters(letters: list[dict]) -> list[dict]:
    """Evaluate each letter and keep only the effectively eligible
    ones, in input order. Fail-closed per letter (malformed letter
    excluded) and as a whole (DB failure -> empty list, never an
    unfiltered pass-through). Steady state is read-only (P2)."""
    def detect(letter):
        text = letter.get("text") or ""
        if letter.get("direction") == "user":
            return crisis.detect_crisis(text), "crisis_detected"
        return crisis.is_crisis_template(text), "crisis_template"
    return _filter_eligible(letters, TYPE_LETTER, detect)


def filter_eligible_memories(memories: list[dict]) -> list[dict]:
    """Evaluate each memory's text and keep only effectively
    eligible memories (own record + lineage inheritance), in input
    order. A memory distilled from a since-invalidated letter is
    excluded even if its own text is clean. Fail-closed like
    filter_eligible_letters; steady state is read-only (P2)."""
    def detect(memory):
        return (crisis.contains_crisis_content(memory.get("text")),
                "crisis_content")
    return _filter_eligible(memories, TYPE_MEMORY, detect)


# ---- explicit state control ----

def set_eligibility(source_id, source_type: str, eligibility: str,
                    risk_class: str | None = None,
                    reason_code: str = "manual",
                    policy_version: int = POLICY_VERSION) -> dict:
    """Explicitly set a record, always bumping eligibility_version.
    Setting ineligible cascades to all lineage descendants in the
    same transaction; setting pending purges descendant memories'
    stored vectors in the same transaction (their own records stay
    eligible so restoring the source restores them, but effective
    eligibility is pending meanwhile). Returns the new record."""
    sid, stype = _norm_id(source_id), _norm_type(source_type)
    if eligibility not in _ELIGIBILITIES:
        raise ValueError(f"unknown eligibility: {eligibility}")
    if risk_class is None:
        risk_class = (RISK_CRISIS if eligibility == INELIGIBLE
                      else RISK_UNKNOWN if eligibility == PENDING
                      else RISK_NONE)
    conn = _connect()
    try:
        ensure_tables(conn)
        with _write_txn(conn):
            record = _set_record(conn, sid, stype, eligibility,
                                 risk_class, reason_code, policy_version)
            if eligibility == INELIGIBLE:
                _invalidate_descendants_conn(
                    conn, sid, stype, "source_invalidated",
                    risk_class=risk_class)
            elif eligibility == ELIGIBLE:
                # A blocking source recovering without a deletion
                # event must not strand derived memories in
                # deletion_pending forever: re-evaluate them in
                # this same transaction (fixpoint, current-revision
                # evidence only, other pending/ineligible records
                # untouched).
                database.reevaluate_deletion_pending_memories_conn(conn)
            return record
    finally:
        conn.close()


def effective_eligibility_conn(conn, source_id, source_type: str) -> str:
    """Effective eligibility inside the caller's transaction
    (own record tightened by lineage inheritance; missing record
    is pending, fail-closed). For callers that must decide on
    eligibility atomically with their own writes — e.g. startup
    supersede recovery converging only eligible facts."""
    return _effective(conn, _norm_id(source_id),
                      _norm_type(source_type), frozenset())


def get_eligibility(source_id, source_type: str) -> dict | None:
    """The stored record, or None when never evaluated."""
    sid, stype = _norm_id(source_id), _norm_type(source_type)
    conn = _connect()
    try:
        ensure_tables(conn)
        with _read_txn(conn):
            return _get_row(conn, sid, stype)
    finally:
        conn.close()


def is_eligible(source_id, source_type: str) -> bool:
    """The single read gate for ordinary paths. True only when the
    object's own record is eligible and every lineage source is
    transitively eligible. Pending / missing / evaluation failure -> False."""
    try:
        sid, stype = _norm_id(source_id), _norm_type(source_type)
        conn = _connect()
        try:
            ensure_tables(conn)
            with _read_txn(conn):
                return _effective(conn, sid, stype, frozenset()) == ELIGIBLE
        finally:
            conn.close()
    except Exception:
        return False


def derived_eligibility(derived_id, derived_type: str) -> str:
    """Inheritance-only verdict from lineage sources (strictest
    wins; no sources or evaluation failure -> pending). Does not consult
    the derived object's own record — use is_eligible for the full
    read gate."""
    try:
        did, dtype = _norm_id(derived_id), _norm_type(derived_type)
        conn = _connect()
        try:
            ensure_tables(conn)
            with _read_txn(conn):
                return _inheritance(conn, did, dtype)
        finally:
            conn.close()
    except Exception:
        return PENDING


# ---- lineage ----

def add_lineage_edge(derived_id, derived_type: str,
                     source_id, source_type: str) -> bool:
    """Record derived <- source. BEGIN IMMEDIATE serializes writers;
    the cycle check (source must not transitively depend on
    derived) and the insert commit together, so concurrent
    A->B / B->A writes cannot jointly close a cycle — the second
    writer waits, then sees the first edge and is rejected with
    LineageCycleError. Duplicate edges are idempotent (returns
    False). If the new source is not eligible, the derived record
    is tightened to the inherited state immediately."""
    did, dtype = _norm_id(derived_id), _norm_type(derived_type)
    sid, stype = _norm_id(source_id), _norm_type(source_type)
    if (did, dtype) == (sid, stype):
        raise LineageCycleError("lineage self-loop is a cycle")
    conn = _connect()
    try:
        ensure_tables(conn)
        with _write_txn(conn):
            cycle = conn.execute(
                "WITH RECURSIVE reach(id, type) AS ("
                " SELECT ?, ?"
                " UNION"
                " SELECT l.source_id, l.source_type FROM content_lineage l"
                " JOIN reach r ON l.derived_id = r.id"
                "              AND l.derived_type = r.type"
                ") SELECT 1 FROM reach WHERE id = ? AND type = ? LIMIT 1",
                (sid, stype, did, dtype),
            ).fetchone()
            if cycle is not None:
                raise LineageCycleError(
                    f"lineage edge {dtype}:{did} <- {stype}:{sid}"
                    " would close a cycle")
            cur = conn.execute(
                "INSERT OR IGNORE INTO content_lineage"
                " (derived_id, derived_type, source_id, source_type,"
                "  created_at) VALUES (?, ?, ?, ?, ?)",
                (did, dtype, sid, stype, _now_iso()),
            )
            inserted = cur.rowcount > 0
            inherited = _inheritance(conn, did, dtype)
            if inherited != ELIGIBLE:
                _set_if_stricter(
                    conn, did, dtype, inherited,
                    RISK_CRISIS if inherited == INELIGIBLE else RISK_UNKNOWN,
                    "lineage_source_not_eligible")
                if inherited == INELIGIBLE:
                    _invalidate_descendants_conn(
                        conn, did, dtype, "source_invalidated")
            return inserted
    finally:
        conn.close()


def lineage_sources(derived_id, derived_type: str) -> list[tuple[str, str]]:
    """Recorded (source_id, source_type) pairs for a derived object."""
    did, dtype = _norm_id(derived_id), _norm_type(derived_type)
    conn = _connect()
    try:
        ensure_tables(conn)
        with _read_txn(conn):
            return _sources(conn, did, dtype)
    finally:
        conn.close()


def clear_lineage_edges(derived_id, derived_type: str) -> int:
    """Drop all lineage edges of a derived object (summary rebuild:
    the old summary was excluded from generation input, so the new
    summary genuinely does not derive from the old sources).
    Callers must add the new edges and publish_derived before the
    rebuilt object is used. Returns edges deleted."""
    did, dtype = _norm_id(derived_id), _norm_type(derived_type)
    conn = _connect()
    try:
        ensure_tables(conn)
        with _write_txn(conn):
            cur = conn.execute(
                "DELETE FROM content_lineage"
                " WHERE derived_id = ? AND derived_type = ?",
                (did, dtype))
            return cur.rowcount
    finally:
        conn.close()


def descendants(source_id, source_type: str) -> list[tuple[str, str]]:
    """All transitive derived objects of a source."""
    sid, stype = _norm_id(source_id), _norm_type(source_type)
    conn = _connect()
    try:
        ensure_tables(conn)
        with _read_txn(conn):
            return _descendants(conn, sid, stype)
    finally:
        conn.close()


def invalidate_descendants(source_id, source_type: str,
                           reason_code: str = "source_invalidated",
                           ) -> list[tuple[str, str]]:
    """Recursively set every descendant of a source ineligible
    (摘要重建/记忆停用 trigger). Does not change the source itself;
    set_eligibility(..., ineligible) already cascades, this is the
    standalone entry for callers that invalidated the source some
    other way. Returns descendants whose record changed."""
    sid, stype = _norm_id(source_id), _norm_type(source_type)
    conn = _connect()
    try:
        ensure_tables(conn)
        with _write_txn(conn):
            return _invalidate_descendants_conn(conn, sid, stype, reason_code)
    finally:
        conn.close()


# ---- publish protocol ----

def snapshot_versions(sources) -> dict[tuple[str, str], int | None]:
    """Capture current eligibility_versions for generation inputs.
    Missing records snapshot as None (publish then fails closed
    unless the source has since been evaluated — and even then the
    version comparison rejects the stale snapshot)."""
    keys = [(_norm_id(sid), _norm_type(stype)) for sid, stype in sources]
    conn = _connect()
    try:
        ensure_tables(conn)
        with _read_txn(conn):
            out: dict[tuple[str, str], int | None] = {}
            for sid, stype in keys:
                row = _get_row(conn, sid, stype)
                out[(sid, stype)] = row["eligibility_version"] if row else None
            return out
    finally:
        conn.close()


def publish_derived(derived_id, derived_type: str,
                    snapshot: dict | None) -> bool:
    """Publish a pending derived object iff, in one BEGIN IMMEDIATE
    transaction: it has lineage sources, every source (and every
    snapshot entry) is effectively eligible, and every source's
    current eligibility_version equals the snapshot taken when
    generation started.

    Failure modes are fail-closed and leave the object unpublished:
    an ineligible source sets the derived record ineligible (and
    cascades); a pending/missing source leaves it pending; a pure
    version mismatch leaves its state untouched but returns False
    so the caller does not use the stale generation. DB errors
    return False. Success sets eligible and bumps the derived
    object's own eligibility_version — a publish is a new
    generation of the content, so downstream snapshots taken
    against the previous publication must not remain valid."""
    did, dtype = _norm_id(derived_id), _norm_type(derived_type)
    snap: dict[tuple[str, str], int | None] = {}
    for (sid, stype), version in (snapshot or {}).items():
        snap[(_norm_id(sid), _norm_type(stype))] = version
    conn = _connect()
    try:
        ensure_tables(conn)
        with _write_txn(conn):
            if _get_row(conn, did, dtype) is None:
                _set_record(conn, did, dtype, PENDING,
                            RISK_UNKNOWN, "pending_publish")
            sources = _sources(conn, did, dtype)
            if not sources:
                _set_if_stricter(conn, did, dtype, PENDING,
                                 RISK_UNKNOWN, "pending_publish")
                return False
            # Every lineage source must be covered by the snapshot;
            # extra snapshot entries (generation inputs that are
            # not lineage edges) are version/eligibility checked too.
            check_keys = list(dict.fromkeys([*sources, *snap.keys()]))
            states: list[str] = []
            version_mismatch = False
            for sid, stype in check_keys:
                states.append(_effective(conn, sid, stype, frozenset()))
                current = _get_row(conn, sid, stype)
                current_version = (current["eligibility_version"]
                                   if current else None)
                if (sid, stype) not in snap or snap[(sid, stype)] != current_version:
                    version_mismatch = True
            strictest = _strictest(states)
            if strictest == INELIGIBLE:
                _set_if_stricter(conn, did, dtype, INELIGIBLE,
                                 RISK_CRISIS, "lineage_source_not_eligible")
                _invalidate_descendants_conn(
                    conn, did, dtype, "source_invalidated")
                return False
            if strictest == PENDING:
                _set_if_stricter(conn, did, dtype, PENDING,
                                 RISK_UNKNOWN, "lineage_source_not_eligible")
                return False
            if version_mismatch:
                return False
            _set_record(conn, did, dtype, ELIGIBLE, RISK_NONE, "published")
            database.reevaluate_deletion_pending_memories_conn(conn)
            return True
    except sqlite3.Error:
        return False
    finally:
        conn.close()


# ---- conn-level helpers for callers that already hold a write
# transaction (correction proposals: source validation, lineage
# edges and the revision append must commit or roll back together;
# opening a second connection there would deadlock / break
# atomicity). Caller owns the transaction and must have ensured
# the tables exist before BEGIN IMMEDIATE. ----

def validate_sources_conn(conn, sources, snapshot) -> bool:
    """True iff every source is effectively eligible AND its
    current eligibility_version equals the generation snapshot.
    A source missing from the snapshot fails closed."""
    snap = {(_norm_id(sid), _norm_type(stype)): version
            for (sid, stype), version in (snapshot or {}).items()}
    for sid, stype in sources:
        key = (_norm_id(sid), _norm_type(stype))
        if _effective(conn, key[0], key[1], frozenset()) != ELIGIBLE:
            return False
        row = _get_row(conn, key[0], key[1])
        current = row["eligibility_version"] if row else None
        if key not in snap or snap[key] != current:
            return False
    return True


def validate_memory_revisions_conn(conn, expected) -> bool:
    """True iff every input memory's current_revision_id still
    equals the revision seen when the prompt was built (Batch 2
    review: eligibility versions do not move when a memory is
    corrected/superseded, so the revision pointer is the TOCTOU
    guard for distillation inputs). Missing memory fails closed;
    an expected None matches only a still-NULL pointer."""
    for memory_id, revision_id in (expected or {}).items():
        row = conn.execute(
            "SELECT current_revision_id FROM memories WHERE id = ?",
            (int(memory_id),)).fetchone()
        if row is None or row[0] != revision_id:
            return False
    return True


def add_lineage_edge_conn(conn, derived_id, derived_type: str,
                          source_id, source_type: str) -> bool:
    """add_lineage_edge inside the caller's transaction. Raises
    LineageCycleError on a cycle (caller rolls back); tightens
    the derived record when the new source is not eligible."""
    did, dtype = _norm_id(derived_id), _norm_type(derived_type)
    sid, stype = _norm_id(source_id), _norm_type(source_type)
    if _would_cycle(conn, did, dtype, sid, stype):
        raise LineageCycleError(
            f"lineage edge {dtype}:{did} <- {stype}:{sid}"
            " would close a cycle")
    cur = conn.execute(
        "INSERT OR IGNORE INTO content_lineage"
        " (derived_id, derived_type, source_id, source_type,"
        "  created_at) VALUES (?, ?, ?, ?, ?)",
        (did, dtype, sid, stype, _now_iso()))
    inherited = _inheritance(conn, did, dtype)
    if inherited != ELIGIBLE:
        _set_if_stricter(
            conn, did, dtype, inherited,
            RISK_CRISIS if inherited == INELIGIBLE else RISK_UNKNOWN,
            "lineage_source_not_eligible")
        if inherited == INELIGIBLE:
            _invalidate_descendants_conn(
                conn, did, dtype, "source_invalidated")
    return cur.rowcount > 0


def evaluate_text_conn(conn, source_id, source_type: str,
                       text: str | None) -> dict:
    """evaluate_text inside the caller's transaction."""
    return _evaluate_conn(
        conn, _norm_id(source_id), _norm_type(source_type),
        crisis.contains_crisis_content(text), "crisis_content")


def _would_cycle(conn, derived_id: str, derived_type: str,
                 source_id: str, source_type: str) -> bool:
    """True if source transitively derives from derived (adding
    derived <- source would close a cycle). Caller owns txn."""
    if (derived_id, derived_type) == (source_id, source_type):
        return True
    row = conn.execute(
        "WITH RECURSIVE reach(id, type) AS ("
        " SELECT ?, ?"
        " UNION"
        " SELECT l.source_id, l.source_type FROM content_lineage l"
        " JOIN reach r ON l.derived_id = r.id"
        "              AND l.derived_type = r.type"
        ") SELECT 1 FROM reach WHERE id = ? AND type = ? LIMIT 1",
        (source_id, source_type, derived_id, derived_type),
    ).fetchone()
    return row is not None


def commit_lineage_and_publish(derived_id, derived_type: str,
                               new_sources, snapshot: dict | None,
                               replace: bool = False,
                               content_writer=None,
                               expected_memory_revisions=None) -> bool:
    """Atomically replace/extend lineage AND publish (review P0-1).

    One BEGIN IMMEDIATE transaction: first validate every source
    (new sources, plus existing edges when replace=False, plus any
    extra snapshot entries) — effectively eligible AND current
    eligibility_version equal to the generation snapshot — and
    reject cycles. Only when ALL checks pass are edges written
    (deleted first when replace=True) and the derived record set
    eligible. Any failure rolls back untouched: a rebuilt summary
    whose publish fails keeps its old text, old edges and old
    record exactly as they were (the previous clear-then-add-then-
    publish sequence could strip/tighten the still-live old
    summary). Callers publishing a brand-new object should mark it
    pending themselves on False so lazy text evaluation cannot
    resurrect it. Empty new_sources with replace=True fails closed
    (no provenance). DB errors return False.

    ``content_writer(conn)``, when given, runs inside the same
    transaction after the edges/record are written, so the derived
    object's content (e.g. the persona_summary body) commits or
    rolls back together with its lineage and eligibility — there
    is no window where new text is live under old provenance, or
    new provenance points at old text. The writer must only use
    the passed connection (opening another connection and writing
    through it would deadlock against the held write lock); a
    writer raising sqlite3.Error returns False after rollback,
    any other exception propagates after rollback (crash
    semantics for the caller)."""
    did, dtype = _norm_id(derived_id), _norm_type(derived_type)
    sources = list(dict.fromkeys(
        (_norm_id(sid), _norm_type(stype)) for sid, stype in new_sources))
    snap: dict[tuple[str, str], int | None] = {}
    for (sid, stype), version in (snapshot or {}).items():
        snap[(_norm_id(sid), _norm_type(stype))] = version
    conn = _connect()
    try:
        ensure_tables(conn)
        with _write_txn(conn):
            existing = [] if replace else _sources(conn, did, dtype)
            check_keys = list(dict.fromkeys(
                [*sources, *existing, *snap.keys()]))
            if not sources and not existing:
                return False
            for sid, stype in sources:
                if _would_cycle(conn, did, dtype, sid, stype):
                    return False
            for sid, stype in check_keys:
                if _effective(conn, sid, stype, frozenset()) != ELIGIBLE:
                    return False
                row = _get_row(conn, sid, stype)
                current = row["eligibility_version"] if row else None
                if (sid, stype) not in snap or snap[(sid, stype)] != current:
                    return False
            # Input-memory revision snapshot (TOCTOU): a memory
            # corrected/superseded during generation does not bump
            # its eligibility version, so compare the revision
            # pointer itself, inside this same transaction.
            if expected_memory_revisions and not \
                    validate_memory_revisions_conn(
                        conn, expected_memory_revisions):
                return False
            if replace:
                conn.execute(
                    "DELETE FROM content_lineage"
                    " WHERE derived_id = ? AND derived_type = ?",
                    (did, dtype))
            for sid, stype in sources:
                conn.execute(
                    "INSERT OR IGNORE INTO content_lineage"
                    " (derived_id, derived_type, source_id, source_type,"
                    "  created_at) VALUES (?, ?, ?, ?, ?)",
                    (did, dtype, sid, stype, _now_iso()))
            _set_record(conn, did, dtype, ELIGIBLE, RISK_NONE, "published")
            if content_writer is not None:
                # Same transaction: a writer failure rolls back the
                # edges, the eligibility record AND any partial
                # content write the writer already made.
                content_writer(conn)
            database.reevaluate_deletion_pending_memories_conn(conn)
            return True
    except PublishRejected:
        return False
    except sqlite3.Error:
        return False
    finally:
        conn.close()
