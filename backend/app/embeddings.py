"""Encrypted memory embeddings + hybrid-recall support (Batch 4, 定稿 §4).

Design (architecture v7.3 §4 / §2.1):
- No vector database. At most 300 memories per (user, character);
  1024-dim float32 vectors are Fernet-encrypted BLOBs in SQLite
  (``memory_embeddings``, bound to a concrete ``revision_id``) and
  decrypted only in memory for brute-force cosine scoring.
- Provider adapter isolation: only providers with a verified
  OpenAI-compatible ``/embeddings`` endpoint are usable —
  SiliconFlow ``BAAI/bge-m3`` (1024-dim, multilingual; listed free
  on SiliconFlow's model page when checked 2026-12-22, rate limits
  apply), DeepInfra ``BAAI/bge-m3`` (same 1024-dim model via its
  OpenAI-compatible /embeddings endpoint; $0.010/1M tokens on
  deepinfra.com when checked 2026-12-22) and Alibaba DashScope
  ``text-embedding-v4`` (1024-dim default, ~CNY 0.5/1M tokens
  Beijing list price when checked).
  Chat availability never implies embedding availability; hunyuan
  and zhipu are NOT embedding targets here. Switching provider or
  model invalidates stored vectors by (provider, model, version,
  dimension) match — vectors from different models are never mixed;
  stale rows are recomputed by the backfill pass.
- What leaves the server: the short memory text alone (backfill),
  or the incoming-letter query text alone (recall). No user /
  character / device identifiers ride along, but the content itself
  can be identifying, so this is not claimed to be anonymisation;
  the privacy policy discloses the flow.
- embedding eligibility (定稿 §4): high-sensitivity memories
  (health_* fact keys, emotion-kind, crisis-content text) are
  never sent for vectorisation — they stay keyword-only. A user
  can also turn cloud embedding off per character
  (memory_settings.embedding_enabled); turning it off deletes the
  stored vectors by default. Explicit retain only keeps the rows
  so re-enabling need not recompute them — without a local query
  model they are NOT used for recall while the switch is off.
- Failure is never fatal: provider errors retry at most twice per
  call, the row is left empty for a later backfill, and recall
  falls back to pure keyword scoring. Reply generation is never
  blocked on embeddings.
"""
import logging
import math
import struct
from operator import mul
from datetime import datetime, timedelta, timezone

from . import crisis, database, usage_ledger
from .crypto import get_fernet

logger = logging.getLogger(__name__)

# Verified embedding-capable providers -> default model. Anything
# not listed here must never receive embedding traffic.
EMBEDDING_PROVIDERS: dict[str, str] = {
    "siliconflow": "BAAI/bge-m3",
    "deepinfra": "BAAI/bge-m3",
    "qwen": "text-embedding-v4",
}
EMBEDDING_DIMENSION = 1024
EMBEDDING_VERSION = "v1"
# Bounded retries per provider call (定稿 §4: ≤2 retries).
MAX_CALL_RETRIES = 2
# Backfill rows attempted per scheduler pass (bounded so a large
# backlog cannot starve reply generation).
BACKFILL_LIMIT = 20
# Per-revision failure backoff: 5m -> 30m -> 6h cap, so a provider
# outage does not burn quota every 5-minute scheduler pass.
_BACKOFF_MINUTES = (5, 30, 360)

COUNT_GENERATED = "记忆向量生成"
COUNT_FAILED = "记忆向量生成失败"
COUNT_SKIPPED_SENSITIVE = "记忆向量跳过高敏感"
COUNT_QUERY_FAILED = "记忆向量查询失败"
COUNT_FALLBACK = "记忆召回关键词回退"


class EmbeddingUnavailable(Exception):
    """No usable embedding target (disabled / unconfigured /
    explicit provider unusable). Callers fall back to keyword."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def _count(name: str) -> None:
    try:
        database.record_violation(name)
    except Exception:  # counting must never break recall/backfill
        pass


def resolve_embedding_target() -> dict:
    """Resolve {provider, model, version, dimension, timeout}.

    Global switch off -> EmbeddingUnavailable. An explicitly named
    provider must be embedding-capable AND configured (enabled +
    key); it never silently falls back to another provider (same
    strictness as the Batch 3 review target). Empty provider =
    auto: SiliconFlow first (bge-m3, cross-language), then
    DeepInfra (same bge-m3), then Qwen.
    """
    if database.get_setting("embedding.enabled", "1") != "1":
        raise EmbeddingUnavailable("cloud embedding disabled in admin")
    from . import llm as _llm
    from . import model_registry
    try:
        entry = model_registry.role_entry("embedding")
    except model_registry.RegistryError as e:
        raise EmbeddingUnavailable(str(e)) from e
    if entry is not None:
        if entry["provider"] not in EMBEDDING_PROVIDERS:
            raise EmbeddingUnavailable(
                f"embedding entry {entry['id']!r} provider "
                f"{entry['provider']!r} has no verified embedding "
                "endpoint in this build")
        cfg = _llm._provider_config(entry["provider"])
        if not (cfg["enabled"] and cfg["api_key"] and cfg["base_url"]):
            raise EmbeddingUnavailable(
                f"embedding entry {entry['id']!r} is not configured "
                "(disabled or missing key)")
        if not entry.get("enabled", True):
            raise EmbeddingUnavailable(
                f"embedding entry {entry['id']!r} is disabled "
                "(configuration error, not a schedule deferral)")
        if not model_registry.is_available(entry):
            raise EmbeddingUnavailable(
                f"embedding entry {entry['id']!r} is outside its "
                "busy/idle window; keyword fallback / backfill waits")
        try:
            timeout = float(database.get_setting(
                "embedding.timeout_seconds", "5") or 5)
        except ValueError:
            timeout = 5.0
        return {
            "provider": entry["provider"], "model": entry["model"],
            "version": f"{entry['provider']}:{entry['model']}:"
                       f"{EMBEDDING_VERSION}",
            "dimension": EMBEDDING_DIMENSION,
            "timeout": max(1.0, min(30.0, timeout)),
        }
    explicit = (database.get_setting("embedding.provider", "")
                or "").strip()
    model_override = (database.get_setting("embedding.model", "")
                      or "").strip()
    try:
        timeout = float(database.get_setting(
            "embedding.timeout_seconds", "5") or 5)
    except ValueError:
        timeout = 5.0
    timeout = max(1.0, min(30.0, timeout))

    def usable(pid: str) -> bool:
        cfg = _llm._provider_config(pid)
        return bool(cfg["enabled"] and cfg["api_key"]
                    and cfg["base_url"])

    if explicit:
        if explicit not in EMBEDDING_PROVIDERS:
            raise EmbeddingUnavailable(
                f"provider {explicit!r} has no verified embedding "
                "endpoint in this build")
        if not usable(explicit):
            raise EmbeddingUnavailable(
                f"explicit embedding provider {explicit!r} is not "
                "configured (disabled or missing key)")
        provider = explicit
    else:
        provider = next(
            (pid for pid in EMBEDDING_PROVIDERS if usable(pid)), None)
        if provider is None:
            raise EmbeddingUnavailable(
                "no embedding-capable provider is configured")
    model = model_override or EMBEDDING_PROVIDERS[provider]
    return {
        "provider": provider,
        "model": model,
        "version": f"{provider}:{model}:{EMBEDDING_VERSION}",
        "dimension": EMBEDDING_DIMENSION,
        "timeout": timeout,
    }


# Rule-based high-sensitivity text gate, shared by stored-memory
# backfill and incoming-letter query embedding (dual-review P1:
# the query path previously had NO gate, so a sensitive letter
# could leave in full even though sensitive memories never did).
# Deliberately conservative: a false positive only costs semantic
# recall for that letter/memory (keyword fallback), while a false
# negative sends sensitive text to a third-party provider. This
# is a keyword/phrase net, not a semantic classifier — novel
# phrasings can still slip through, which the privacy policy
# wording ("highly sensitive ... are never sent") is backed by
# this net + fact_key/kind gates + the per-character user switch.
_SENSITIVE_ZH = (
    # health / mental health
    "医院", "住院", "手术", "诊断", "确诊", "癌症", "肿瘤", "糖尿病",
    "高血压", "心脏病", "抑郁", "忧郁", "焦虑症", "精神科", "心理治疗",
    "吃药", "服药", "化疗", "透析", "怀孕", "流产", "堕胎", "艾滋",
    "乙肝", "癫痫", "中风", "骨折", "慢性病", "绝症", "病危",
    # family / relationship conflict & violence
    "家暴", "家庭暴力", "家庭矛盾", "夫妻吵架", "婚姻危机", "离婚",
    "出轨", "外遇", "婆媳", "打老婆", "打老公", "打孩子", "虐待", "性侵",
    "强奸", "猥亵", "骚扰我", "跟踪我",
    # grief / trauma / severe emotion
    "丧亲", "去世了", "过世了", "创伤", "崩溃了", "绝望",
    # financial / legal distress
    "破产", "欠债", "高利贷", "被起诉", "坐牢", "判刑", "拘留",
)
_SENSITIVE_EN = (
    "hospital", "surgery", "diagnosed", "diagnosis", "cancer",
    "tumor", "tumour", "diabetes", "depression", "depressed",
    "anxiety disorder", "mental illness", "chemotherapy",
    "dialysis", "pregnant", "pregnancy", "miscarriage", "abortion",
    "hiv", "epilepsy", "stroke", "chronic illness", "terminally ill",
    "domestic violence", "domestic abuse", "family conflict",
    "marital conflict", "divorce", "affair", "cheating on me",
    "abused me", "sexual assault", "raped", "molested",
    "stalking me", "grieving", "bereavement", "trauma",
    "bankruptcy", "bankrupt", "in debt", "lawsuit", "sued me",
    "prison sentence",
)


# Traditional -> simplified map covering every character the
# _SENSITIVE_ZH list relies on (round 2 P1: zh-Hant is a
# supported product language, and 繁體 text like 我母親確診高血壓
# or 鬧到要離婚 must hit the same net as simplified). Local
# normalisation only — the original text is never altered.
_TRAD_TO_SIMP = str.maketrans({
    "醫": "医", "術": "术", "診": "诊", "斷": "断", "確": "确",
    "腫": "肿", "壓": "压", "臟": "脏", "憂": "忧", "鬱": "郁",
    "慮": "虑", "療": "疗", "藥": "药", "懷": "怀", "產": "产",
    "墮": "堕", "愛": "爱", "滋": "滋", "癲": "癫", "癇": "痫",
    "風": "风", "絕": "绝", "機": "机", "離": "离", "軌": "轨",
    "強": "强", "姦": "奸", "褻": "亵", "騷": "骚", "擾": "扰",
    "蹤": "踪", "喪": "丧", "親": "亲", "過": "过", "創": "创",
    "傷": "伤", "崩": "崩", "潰": "溃", "絕": "绝", "產": "产",
    "債": "债", "貸": "贷", "訴": "诉", "媽": "妈", "鬧": "闹",
    "樓": "楼", "遺": "遗", "書": "书", "殺": "杀", "盡": "尽",
    "輕": "轻", "著": "着", "沒": "没", "結": "结", "殘": "残",
    "尋": "寻", "見": "见", "會": "会", "從": "从", "預": "预",
    "遠": "远", "這": "这", "個": "个", "們": "们", "為": "为",
    "裡": "里", "麼": "么", "還": "还",
})


def text_is_sensitive(text: str | None) -> bool:
    """True when text must not leave for cloud embedding."""
    text = text or ""
    if crisis.contains_crisis_content(text):
        return True
    normalised = text.translate(_TRAD_TO_SIMP)
    if any(term in normalised for term in _SENSITIVE_ZH):
        return True
    lowered = text.lower()
    return any(term in lowered for term in _SENSITIVE_EN)


def embedding_eligible(memory: dict) -> bool:
    """High-sensitivity memories never leave for vectorisation
    (定稿 §4): health_* facts (prefix, so future health keys are
    covered), emotion-kind memories, crisis content, and any
    text matching the shared sensitive-text net. They remain
    keyword-recallable."""
    if (memory.get("fact_key") or "").startswith("health"):
        return False
    if (memory.get("kind") or "") == "emotion":
        return False
    if text_is_sensitive(memory.get("text") or ""):
        return False
    return True


def normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    if norm == 0.0:
        return list(vector)
    return [x / norm for x in vector]


def pack_vector(vector: list[float]) -> bytes:
    """Unit-normalised float32 little-endian, Fernet-encrypted.
    Zero plaintext vector bytes at rest; normalising at write
    time makes recall a bare dot product (定稿 §4: 300 memories
    scored in <20ms)."""
    raw = struct.pack(f"<{len(vector)}f", *normalize(vector))
    return get_fernet().encrypt(raw)


def unpack_vector(blob: bytes | None,
                  dimension: int) -> list[float] | None:
    if not blob:
        return None
    try:
        raw = get_fernet().decrypt(bytes(blob))
        if len(raw) != 4 * dimension:
            return None
        return list(struct.unpack(f"<{dimension}f", raw))
    except Exception:
        return None


def cosine(a: list[float], b: list[float]) -> float:
    """Dot product of unit vectors (pack_vector / embed_query
    normalise), clamped to [0, 1]: negative similarity is
    "unrelated" for recall, never a penalty below zero."""
    if not a or not b or len(a) != len(b):
        return 0.0
    return max(0.0, min(1.0, sum(map(mul, a, b))))


def embed_texts(texts: list[str], target: dict | None = None,
                max_retries: int | None = None,
                ) -> list[list[float]]:
    """Embed texts via the resolved provider, ≤2 retries.

    Raises EmbeddingUnavailable when no target is usable and
    llm.LLMError when the provider call keeps failing. Vectors
    with a wrong dimension are rejected, never stored mixed.
    """
    from . import llm as _llm
    target = target or resolve_embedding_target()
    last_error: Exception | None = None
    retries = MAX_CALL_RETRIES if max_retries is None \
        else max(0, int(max_retries))
    for _attempt in range(retries + 1):
        try:
            with usage_ledger.usage_context(chain="embedding"):
                vectors = _llm.call_embeddings(
                    target["provider"], target["model"], texts,
                    timeout=target["timeout"],
                    dimension=target["dimension"])
            break
        except usage_ledger.OptionalCallPaused:
            raise  # wallet pause: never retry, never provider failure
        except Exception as e:  # provider HTTP/timeout/bad body
            last_error = e
    else:
        raise _llm.LLMError(
            f"embedding call failed after retries: {last_error}")
    if len(vectors) != len(texts):
        raise _llm.LLMError(
            "embedding provider returned wrong vector count")
    for vector in vectors:
        if len(vector) != target["dimension"] or not all(
                isinstance(x, (int, float)) and math.isfinite(x)
                for x in vector):
            raise _llm.LLMError(
                "embedding provider returned invalid vector")
    return [[float(x) for x in v] for v in vectors]


def embed_query(text: str, target: dict | None = None,
                ) -> tuple[list[float] | None, dict | None]:
    """Query vector for recall, or (None, None) -> keyword fallback.
    Never raises: a slow/broken embedding provider must not block
    or fail reply generation."""
    text = (text or "").strip()
    if not text:
        return None, None
    if text_is_sensitive(text):
        # Sensitive incoming letter: never sent for a query
        # vector; recall falls back to keyword for this letter.
        _count(COUNT_SKIPPED_SENSITIVE)
        return None, None
    try:
        target = target or resolve_embedding_target()
        # Query path is synchronous inside reply generation: one
        # attempt, capped at 5s total, then keyword fallback.
        # (Backfill keeps its own retries + row backoff.)
        query_target = dict(target)
        query_target["timeout"] = min(
            float(target.get("timeout") or 5), 5.0)
        return normalize(embed_texts(
            [text[:4000]], query_target, max_retries=0)[0]), target
    except usage_ledger.OptionalCallPaused:
        return None, None  # silent keyword fallback, not a fault
    except Exception:
        _count(COUNT_QUERY_FAILED)
        return None, None


def load_vectors(device_id: str, character_id: str,
                 target: dict) -> dict[int, list[float]]:
    """Current-revision vectors matching the target model exactly,
    keyed by revision_id. Stale-model rows are invisible here (and
    recomputed by backfill); disabled memories' vectors are
    excluded even if a row somehow survived."""
    with database.connect() as conn:
        if not _table_exists(conn):
            return {}
        eligibility_clause = ""
        if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = 'content_eligibility'").fetchone():
            eligibility_clause = (
                "  AND NOT EXISTS (SELECT 1"
                " FROM content_eligibility ce"
                "   WHERE ce.source_id = CAST(m.id AS TEXT)"
                "   AND ce.source_type = 'memory'"
                "   AND ce.eligibility != 'eligible')")
        rows = conn.execute(
            "SELECT e.revision_id, e.embedding,"
            " e.embedding_dimension, m.id"
            " FROM memory_embeddings e"
            " JOIN memories m ON m.id = e.memory_id"
            "  AND m.current_revision_id = e.revision_id"
            " WHERE e.device_id = ? AND e.character_id = ?"
            "  AND e.embedding IS NOT NULL"
            "  AND e.embedding_eligible = 1"
            "  AND e.embedding_model = ?"
            "  AND e.embedding_version = ?"
            "  AND m.disabled = 0 AND m.faded = 0"
            # Explicit non-eligible own record (ineligible /
            # deletion_pending) hides the vector even if a row
            # somehow survived cleanup. A missing record is also
            # fail-closed in the effective-eligibility filter
            # below (P2): upstream filter_eligible_memories runs
            # evaluate-on-read before recall, so a legitimate
            # legacy memory has a record by the time we load.
            + eligibility_clause,
            (device_id, character_id, target["model"],
             target["version"])).fetchall()
        if eligibility_clause:
            # Round 2 P1: own-record check above misses inherited
            # tightening — a lineage source set to pending leaves
            # the memory's own record eligible while its EFFECTIVE
            # eligibility is pending. Filter on effective
            # eligibility only: a missing own record means
            # effective pending (fail-closed), never a pass —
            # otherwise a legacy memory with no record but a
            # pending lineage source would load its vector.
            from . import eligibility as _eligibility
            rows = [r for r in rows
                    if _eligibility.effective_eligibility_conn(
                        conn, r[3], _eligibility.TYPE_MEMORY)
                    == _eligibility.ELIGIBLE]
    # Decrypted-vector cache: Fernet-decrypting 300 vectors per
    # reply would alone eat the <20ms recall budget. The DB query
    # above is the authority every call — cached vectors are only
    # reused for revision ids the query just returned (current,
    # enabled, model-matching), so deletion / disable / PATCH /
    # model switch can never resurrect a stale vector. Bounded
    # to a few pairs; a restart simply re-decrypts.
    key = (device_id, character_id, target["version"])
    cached = _VECTOR_CACHE.get(key, {})
    out: dict[int, list[float]] = {}
    for row in rows:
        revision_id = int(row[0])
        vector = cached.get(revision_id)
        if vector is None:
            vector = unpack_vector(row[1], int(row[2]))
        if vector is not None:
            out[revision_id] = vector
    if len(_VECTOR_CACHE) >= 50 and key not in _VECTOR_CACHE:
        _VECTOR_CACHE.clear()
    _VECTOR_CACHE[key] = out
    return out


_VECTOR_CACHE: dict[tuple, dict[int, list[float]]] = {}


def _table_exists(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table'"
        " AND name = 'memory_embeddings'").fetchone() is not None


def _upsert_row(conn, memory: dict, *, eligible: bool,
                vector: list[float] | None, target: dict | None,
                attempts: int = 0, error_code: str | None = None,
                next_retry_at: str | None = None) -> None:
    conn.execute(
        "INSERT INTO memory_embeddings (revision_id, memory_id,"
        " device_id, character_id, embedding, embedding_provider,"
        " embedding_model, embedding_version, embedding_dimension,"
        " embedding_created_at, embedding_eligible, attempts,"
        " last_error_code, next_retry_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(revision_id) DO UPDATE SET"
        "  memory_id = excluded.memory_id,"
        "  device_id = excluded.device_id,"
        "  character_id = excluded.character_id,"
        "  embedding = excluded.embedding,"
        "  embedding_provider = excluded.embedding_provider,"
        "  embedding_model = excluded.embedding_model,"
        "  embedding_version = excluded.embedding_version,"
        "  embedding_dimension = excluded.embedding_dimension,"
        "  embedding_created_at = excluded.embedding_created_at,"
        "  embedding_eligible = excluded.embedding_eligible,"
        "  attempts = excluded.attempts,"
        "  last_error_code = excluded.last_error_code,"
        "  next_retry_at = excluded.next_retry_at",
        (memory["current_revision_id"], memory["id"],
         memory["device_id"], memory["character_id"],
         pack_vector(vector) if vector is not None else None,
         target["provider"] if target else None,
         target["model"] if target else None,
         target["version"] if target else None,
         len(vector) if vector is not None
         else (target["dimension"] if target else None),
         _now_iso() if vector is not None else None,
         1 if eligible else 0, attempts, error_code, next_retry_at))


def _writeback_allowed(conn, memory: dict) -> bool:
    """Atomic re-check inside the caller's BEGIN IMMEDIATE
    transaction before a backfill result (or failure row) is
    written (dual-review P1): the provider call ran outside any
    transaction, so the user switch, content eligibility,
    disabled/faded state and current revision may all have
    moved. Writing without re-checking resurrects vectors the
    user just deleted by turning cloud embedding off, or that
    an invalidation just purged."""
    row = conn.execute(
        "SELECT m.current_revision_id, m.disabled, m.faded,"
        " COALESCE(s.embedding_enabled, 1)"
        " FROM memories m"
        " LEFT JOIN memory_settings s"
        "  ON s.device_id = m.device_id"
        "  AND s.character_id = m.character_id"
        " WHERE m.id = ?", (memory["id"],)).fetchone()
    if row is None:
        return False
    if row[0] != memory["current_revision_id"] or row[1] or row[2]:
        return False
    if not row[3]:
        return False
    from . import eligibility as _eligibility
    return _eligibility.effective_eligibility_conn(
        conn, memory["id"], _eligibility.TYPE_MEMORY) == \
        _eligibility.ELIGIBLE


def process_embedding_backfill(limit: int = BACKFILL_LIMIT) -> dict:
    """Scheduler pass: vectorise current revisions that lack a
    vector for the current target model (new memories, PATCHed
    memories whose old vector was cleared, model switches).

    Gates, in order: global switch + usable provider; per-user
    cloud-embedding switch; content eligibility (crisis-derived
    memories never vectorise — an existing vector is deleted);
    high-sensitivity eligibility (keyword-only). Failures record
    attempts + backoff and never raise into the scheduler pass.
    """
    result = {"processed": 0, "generated": 0, "failed": 0,
              "skipped_sensitive": 0, "skipped_ineligible": 0,
              "skipped_user_off": 0, "skipped_wallet_paused": 0,
              "unavailable": False}
    try:
        target = resolve_embedding_target()
    except EmbeddingUnavailable:
        result["unavailable"] = True
        return result
    with database.connect() as conn:
        if not _table_exists(conn):
            result["unavailable"] = True
            return result
        # Sweep (dual-review P1): vectors whose memory has since
        # become explicitly non-eligible (crisis rescan, lineage
        # invalidation, deletion_pending) are deleted even though
        # the candidate query below only selects missing/stale
        # vectors and would never revisit a valid-looking row.
        # Eligibility transitions also delete in-transaction;
        # this pass is the belt-and-braces for any path that
        # tightened eligibility without the hook.
        if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = 'content_eligibility'").fetchone():
            conn.execute(
                "DELETE FROM memory_embeddings WHERE memory_id IN"
                " (SELECT CAST(source_id AS INTEGER)"
                "  FROM content_eligibility"
                "  WHERE source_type = 'memory'"
                "  AND eligibility != 'eligible')")
            # Round 2 P1: inherited tightening (lineage source
            # pending/ineligible) leaves the memory's own record
            # eligible, so the SQL sweep above cannot see it.
            # Sweep by EFFECTIVE eligibility too.
            from . import eligibility as _eligibility
            for (memory_id,) in conn.execute(
                    "SELECT DISTINCT memory_id"
                    " FROM memory_embeddings"
                    " WHERE embedding IS NOT NULL").fetchall():
                if _eligibility._get_row(
                        conn, str(memory_id),
                        _eligibility.TYPE_MEMORY) is None:
                    continue
                if _eligibility.effective_eligibility_conn(
                        conn, memory_id,
                        _eligibility.TYPE_MEMORY) \
                        != _eligibility.ELIGIBLE:
                    conn.execute(
                        "DELETE FROM memory_embeddings"
                        " WHERE memory_id = ?", (memory_id,))
        rows = conn.execute(
            "SELECT m.id, m.device_id, m.character_id,"
            " m.current_revision_id, m.importance, m.recall_count,"
            " m.created_at, m.updated_at, m.faded, m.disabled,"
            " r.kind, r.text, r.entity, r.fact_key, r.confidence,"
            " r.status, r.valid_until,"
            " COALESCE(s.embedding_enabled, 1) AS embedding_enabled,"
            " (SELECT MAX(ms.source_letter_id) FROM memory_sources ms"
            "  WHERE ms.revision_id = m.current_revision_id)"
            "  AS source_letter_id,"
            " e.attempts AS emb_attempts"
            " FROM memories m"
            " JOIN memory_revisions r"
            "  ON r.revision_id = m.current_revision_id"
            " LEFT JOIN memory_settings s"
            "  ON s.device_id = m.device_id"
            "  AND s.character_id = m.character_id"
            " LEFT JOIN memory_embeddings e"
            "  ON e.revision_id = m.current_revision_id"
            " WHERE m.disabled = 0 AND m.faded = 0"
            "  AND r.status NOT IN"
            "   ('superseded', 'historical', 'resolved')"
            "  AND (e.revision_id IS NULL"
            "       OR e.embedding IS NULL"
            "       OR e.embedding_model IS NOT ?"
            "       OR e.embedding_version IS NOT ?)"
            "  AND (e.next_retry_at IS NULL OR e.next_retry_at <= ?)"
            # A recorded ineligible row for THIS revision is final
            # until the revision changes; do not re-scan it forever.
            "  AND NOT (e.embedding_eligible = 0"
            "           AND e.embedding IS NULL"
            "           AND e.embedding_version IS NOT NULL)"
            " ORDER BY m.updated_at ASC LIMIT ?",
            (target["model"], target["version"], _now_iso(),
             max(1, int(limit)) * 4)).fetchall()
    candidates = [database._decrypt_row(dict(r)) for r in rows]

    from . import eligibility as _eligibility
    eligible_ids = {m["id"] for m in
                    _eligibility.filter_eligible_memories(candidates)}

    todo: list[dict] = []
    for memory in candidates:
        if len(todo) >= max(1, int(limit)):
            break
        result["processed"] += 1
        if not memory.get("embedding_enabled"):
            result["skipped_user_off"] += 1
            continue
        if memory["id"] not in eligible_ids:
            # Crisis-derived / pending / invalidated: never
            # vectorise, and delete any vector that predates the
            # invalidation (derived-object cleanup, §1.1).
            result["skipped_ineligible"] += 1
            with database.connect() as conn:
                conn.execute(
                    "DELETE FROM memory_embeddings"
                    " WHERE memory_id = ?",
                    (memory["id"],))
            continue
        if not embedding_eligible(memory):
            result["skipped_sensitive"] += 1
            _count(COUNT_SKIPPED_SENSITIVE)
            with database.connect() as conn:
                _upsert_row(conn, memory, eligible=False,
                            vector=None, target=target)
            continue
        todo.append(memory)

    if not todo:
        return result
    # Wallet Batch 2: backfill is optional and cap-gated per
    # user, so batch per device (attribution + daily line are
    # per principal; a mixed batch could neither reserve nor
    # charge correctly). Only short memory texts leave the
    # server, no identifiers attached. A wallet pause skips the
    # device group WITHOUT burning attempts/backoff — it is not
    # a provider failure and retries next pass / next day.
    # Split by source letter too: the 50k tier is per letter, so
    # a memory is gated against (and charged to) its latest
    # source letter; source-less memories form a device bucket
    # (letter_id=None, daily line only).
    groups: dict[tuple, list[dict]] = {}
    for memory in todo:
        groups.setdefault(
            (memory["device_id"], memory.get("source_letter_id")),
            []).append(memory)
    for (device_id, source_letter_id), group in groups.items():
        try:
            with usage_ledger.usage_context(
                    chain="embedding", device_id=device_id,
                    letter_id=source_letter_id):
                vectors = embed_texts(
                    [(m.get("text") or "")[:2000] for m in group],
                    target)
        except usage_ledger.OptionalCallPaused:
            result["skipped_wallet_paused"] += len(group)
            continue
        except Exception:
            vectors = None
        if vectors is None:
            for memory in group:
                attempts = int(memory.get("emb_attempts") or 0) + 1
                delay = _BACKOFF_MINUTES[
                    min(attempts - 1, len(_BACKOFF_MINUTES) - 1)]
                with database.connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        if _writeback_allowed(conn, memory):
                            _upsert_row(
                                conn, memory, eligible=True,
                                vector=None, target=target,
                                attempts=attempts,
                                error_code="provider_error",
                                next_retry_at=(_now() + timedelta(
                                    minutes=delay)).isoformat())
                            result["failed"] += 1
                            _count(COUNT_FAILED)
                        conn.execute("COMMIT")
                    except BaseException:
                        conn.execute("ROLLBACK")
                        raise
            continue
        for memory, vector in zip(group, vectors):
            # Atomic writeback gate (see _writeback_allowed):
            # PATCH, disable/fade, user switch-off and eligibility
            # invalidation during the provider call all block the
            # write in the same transaction that performs it.
            with database.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    allowed = _writeback_allowed(conn, memory)
                    if allowed:
                        _upsert_row(conn, memory, eligible=True,
                                    vector=vector, target=target)
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            if not allowed:
                continue
            result["generated"] += 1
            _count(COUNT_GENERATED)
    return result

def delete_vectors_for_pair(device_id: str, character_id: str) -> int:
    """User turned cloud embedding off: stored vectors go too
    (定稿 §4 default), unless the caller explicitly retains."""
    with database.connect() as conn:
        if not _table_exists(conn):
            return 0
        cur = conn.execute(
            "DELETE FROM memory_embeddings"
            " WHERE device_id = ? AND character_id = ?",
            (device_id, character_id))
        return cur.rowcount
