"""Strict structured-output contract for memory consolidation.

Design source: Slowfriend 记忆性格演化架构设计定稿 §2.1/§2.3/§3.2/§3.3
(Batch 1 / L structured output, Batch 2 / B+J controlled enums and
correction proposals). The model may only *propose* memories and
corrections; nothing it returns becomes a memory, a revision or a
persona summary until it passes this deterministic schema and the
backend transaction checks in evolution/database.

Contract (schema_version ``consolidation-schema-v2``; v1 payloads
with only the old fields remain valid — new fields are optional and
only appear in the normalized output when the model supplied them,
so stored v1 validated results re-validate unchanged):

- Top level must be a JSON object with fields drawn only from
  ``memories`` / ``persona_summary`` / ``corrections`` (the first
  two required). **Unknown fields are rejected** (not silently
  ignored) at every level.
- ``memories`` is a list of at most 5 items, at most 1 of kind
  ``insight``. Each item is an object with fields drawn only from
  ``kind`` / ``text`` / ``emotion`` / ``importance`` plus the
  Batch 2 controlled fields ``entity`` / ``fact_key`` /
  ``subject_label`` / ``confidence`` / ``update_reason`` /
  ``valid_from`` / ``valid_to`` / ``valid_until`` / ``event_time``
  / ``time_precision`` (enums below; the model may not invent
  values):
- ``corrections`` is a list of at most 5 correction *proposals*
  (§3.3): ``target_memory_id`` (the [#id] shown in the prompt),
  ``text`` (the corrected fact), optional ``kind`` / ``entity`` /
  ``fact_key`` / ``correction_type`` / validity fields. The
  backend verifies the target belongs to the current
  (device, character) before applying anything.

  - ``kind`` (required): one of :data:`MEMORY_KINDS` — the same set
    ``database.MEMORY_KINDS`` exposes (single source of truth here,
    re-exported by ``database`` so the two can never drift).
  - ``text`` (required): non-empty string after stripping, at most
    200 chars (Chinese) / 240 chars (English) — the caps the apply
    path historically enforced silently, now checked up front so an
    over-long memory triggers the correction retry instead of being
    dropped without a trace.
  - ``emotion`` (optional, nullable): string of at most 32 chars;
    ``null`` / missing / empty string normalize to ``None``. For
    ``insight`` items any emotion is normalized away to ``None``
    (the prompt already forbids it; dropping is safer than failing
    an otherwise valid batch over a label).
  - ``importance`` (optional): a JSON number (int or float, never
    bool, never a numeric string, finite) in [0, 1]. Missing
    normalizes to 0.6, the historical default.

- ``persona_summary`` (required): string, at most 200 chars
  (Chinese) / 480 chars (English). May be empty — empty means "no
  summary update", matching the historical apply semantics.

Parsing is strict JSON over the *whole* output: an optional single
markdown code fence (``` or ```json) wrapping the entire payload is
stripped, and the remainder must parse with ``json.loads`` as-is.
Prose before/after the object, brace-truncation salvage, trailing
commas, duplicate object keys and non-JSON constants
(``NaN``/``Infinity``) are all rejected.

Validation collects *all* errors (path-qualified, value-free: error
strings never echo memory/summary text) so the one correction retry
can fix everything in a single round trip.
"""
import hashlib
import json
import math
import re
import uuid

from .lang import EN

# Version stamps recorded on every consolidation job (applied ledger
# and pending queue alike). Bump PROMPT_VERSION whenever any
# CONSOLIDATION_SYSTEM* template changes wording, EXTRACTOR_VERSION
# when the extraction/apply logic changes behaviour, SCHEMA_VERSION
# when this contract changes. A version change yields a new
# idempotency key, i.e. an intentional re-extraction (定稿 §3.2);
# retries of the same job keep the same key and never re-apply.
EXTRACTOR_VERSION = "consolidation-extractor-v2"
PROMPT_VERSION = "consolidation-prompt-v2"
SCHEMA_VERSION = "consolidation-schema-v2"

MEMORY_KINDS = frozenset({
    "profile", "preference", "milestone", "progress", "note",
    "emotion", "insight",
})

# ---- Batch 2 controlled enums (定稿 §2.1/§2.3; LLM may not invent) ----
FAMILY_ROLES = frozenset({
    "mother", "father", "spouse", "partner", "child", "sibling",
    "grandparent", "other",
})
ENTITIES = frozenset(
    {"user", "user.friend", "other"}
    | {f"user.family.{role}" for role in FAMILY_ROLES})
FACT_KEYS = frozenset({
    "primary_residence", "temporary_location", "work_location",
    "travel_destination", "occupation", "company",
    "relationship_status", "family_member", "health_self",
    "health_family", "pet", "goal_active", "habit", "hobby", "other",
})
# Single-value slots may auto-supersede under §2.3 typed rules;
# multi-value slots only append / correction-by-id, never overwrite
# by key (two cats must not cover each other).
SINGLE_VALUE_FACT_KEYS = frozenset({
    "primary_residence", "temporary_location", "work_location",
    "travel_destination", "occupation", "company",
    "relationship_status", "health_self",
})
MULTI_VALUE_FACT_KEYS = frozenset({
    "family_member", "health_family", "pet", "goal_active",
    "habit", "hobby",
})
CONFIDENCES = frozenset({"high", "medium", "low"})
MEMORY_STATUSES = frozenset({
    "active", "resolved", "superseded", "disputed", "historical",
})
UPDATE_REASONS = frozenset({
    "correction", "new_period", "temporary_change", "contradiction",
    "unknown",
})
TIME_PRECISIONS = frozenset({"exact", "day", "month", "year", "fuzzy"})
EVIDENCE_TYPES = frozenset({
    "direct", "correction", "repeated", "inference",
})

MAX_MEMORIES = 5
MAX_CORRECTIONS = 5
MAX_INSIGHTS = 1
MAX_EMOTION_CHARS = 32
MAX_SUBJECT_LABEL_CHARS = 64
DEFAULT_IMPORTANCE = 0.6

_TOP_FIELDS = frozenset({"memories", "persona_summary", "corrections"})
_MEMORY_FIELDS = frozenset({
    "kind", "text", "emotion", "importance", "entity", "fact_key",
    "subject_label", "confidence", "update_reason", "valid_from",
    "valid_to", "valid_until", "event_time", "time_precision",
})
_CORRECTION_FIELDS = frozenset({
    "target_memory_id", "text", "kind", "entity", "fact_key",
    "subject_label", "correction_type", "valid_from", "valid_to",
    "valid_until", "event_time", "time_precision",
})
_TIME_FIELDS = ("valid_from", "valid_to", "valid_until", "event_time")
_TIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?"
    r"(Z|[+-]\d{2}:?\d{2})?)?$")

# Whole-payload markdown fence: opening ``` with an optional json
# info string, closing ``` on its own line, nothing outside.
_FENCE_RE = re.compile(
    r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n?```", re.DOTALL | re.IGNORECASE)


def _text_cap(language: str | None) -> int:
    return 240 if language == EN else 200


def _summary_cap(language: str | None) -> int:
    return 480 if language == EN else 200


class ConsolidationSchemaError(ValueError):
    """LLM consolidation output failed strict parsing/validation.

    ``errors`` holds every problem found (path-qualified, without
    echoing payload values) for the correction prompt and for the
    pending-queue record.
    """

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def _reject_constant(name: str):
    raise ValueError(f"non-JSON constant {name}")


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    obj: dict = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate object key {key[:64]!r}")
        obj[key] = value
    return obj


def parse_consolidation_json(raw: str) -> object:
    """Strictly parse the model's whole output as JSON.

    Only concession: one markdown code fence wrapping the entire
    payload. Anything else around the JSON (prose, a second object,
    trailing commas) is an error — never salvaged by slicing from
    the first ``{`` to the last ``}``.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ConsolidationSchemaError(["output: empty or not a string"])
    text = raw.strip()
    fence = _FENCE_RE.fullmatch(text)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(
            text,
            parse_constant=_reject_constant,
            object_pairs_hook=_no_duplicate_keys,
        )
    except ValueError as exc:
        raise ConsolidationSchemaError(
            [f"output: not strict JSON ({exc})"]) from None


def validate_consolidation(data: object,
                           language: str | None = None) -> dict:
    """Validate parsed consolidation output; return the normalized
    ``{"memories": [...], "persona_summary": str}`` dict or raise
    :class:`ConsolidationSchemaError` with all errors collected."""
    errors: list[str] = []
    if not isinstance(data, dict):
        raise ConsolidationSchemaError(
            [f"output: top level must be an object, got "
             f"{type(data).__name__}"])
    unknown = sorted(set(data) - _TOP_FIELDS)
    if unknown:
        errors.append(
            "output: unknown field(s) "
            + ", ".join(repr(k[:64]) for k in unknown)
            + " (allowed: memories, persona_summary, corrections)")
    for field in ("memories", "persona_summary"):
        if field not in data:
            errors.append(f"output.{field}: required field missing")

    memories_out: list[dict] = []
    raw_memories = data.get("memories")
    if "memories" in data:
        if not isinstance(raw_memories, list):
            errors.append(
                f"output.memories: must be an array, got "
                f"{type(raw_memories).__name__}")
        else:
            if len(raw_memories) > MAX_MEMORIES:
                errors.append(
                    f"output.memories: at most {MAX_MEMORIES} items, "
                    f"got {len(raw_memories)}")
            insights = 0
            for i, item in enumerate(raw_memories):
                normalized = _validate_memory(item, i, language, errors)
                if normalized is not None:
                    if normalized["kind"] == "insight":
                        insights += 1
                    memories_out.append(normalized)
            if insights > MAX_INSIGHTS:
                errors.append(
                    f"output.memories: at most {MAX_INSIGHTS} insight, "
                    f"got {insights}")

    summary = ""
    if "persona_summary" in data:
        raw_summary = data["persona_summary"]
        if not isinstance(raw_summary, str):
            errors.append(
                f"output.persona_summary: must be a string, got "
                f"{type(raw_summary).__name__}")
        else:
            summary = raw_summary.strip()
            cap = _summary_cap(language)
            if len(summary) > cap:
                errors.append(
                    f"output.persona_summary: at most {cap} chars, "
                    f"got {len(summary)}")

    corrections_out: list[dict] = []
    if "corrections" in data:
        raw_corrections = data.get("corrections")
        if not isinstance(raw_corrections, list):
            errors.append(
                f"output.corrections: must be an array, got "
                f"{type(raw_corrections).__name__}")
        else:
            if len(raw_corrections) > MAX_CORRECTIONS:
                errors.append(
                    f"output.corrections: at most {MAX_CORRECTIONS} "
                    f"items, got {len(raw_corrections)}")
            for i, item in enumerate(raw_corrections):
                normalized = _validate_correction(
                    item, i, language, errors)
                if normalized is not None:
                    corrections_out.append(normalized)

    if errors:
        raise ConsolidationSchemaError(errors)
    out = {"memories": memories_out, "persona_summary": summary}
    # Only present when the model supplied it: v1 payloads (and
    # stored v1 validated results) normalize to the exact v1 shape.
    if "corrections" in data:
        out["corrections"] = corrections_out
    return out


def _validate_optional_fact_fields(item: dict, path: str,
                                   errors: list[str],
                                   fields: tuple[str, ...]) -> dict:
    """Validate the Batch 2 optional controlled fields present in
    ``item``; return {field: normalized} for supplied non-null
    values only. Enum values are never invented/coerced."""
    ok = True
    out: dict = {}
    enum_fields = {
        "entity": ENTITIES, "fact_key": FACT_KEYS,
        "confidence": CONFIDENCES, "update_reason": UPDATE_REASONS,
        "correction_type": UPDATE_REASONS,
        "time_precision": TIME_PRECISIONS,
    }
    for field in fields:
        if field not in item or item[field] is None:
            continue
        value = item[field]
        if field in enum_fields:
            if not isinstance(value, str) \
                    or value not in enum_fields[field]:
                errors.append(
                    f"{path}.{field}: must be one of "
                    + "|".join(sorted(enum_fields[field])))
                ok = False
            else:
                out[field] = value
        elif field == "subject_label":
            if not isinstance(value, str) \
                    or not value.strip() \
                    or len(value.strip()) > MAX_SUBJECT_LABEL_CHARS:
                errors.append(
                    f"{path}.subject_label: must be a non-empty "
                    f"string of at most {MAX_SUBJECT_LABEL_CHARS} "
                    f"chars")
                ok = False
            else:
                out[field] = value.strip()
        elif field in _TIME_FIELDS:
            if not isinstance(value, str) \
                    or not _TIME_RE.match(value.strip()):
                errors.append(
                    f"{path}.{field}: must be an ISO date or "
                    f"datetime (YYYY-MM-DD[...]) or null")
                ok = False
            else:
                out[field] = value.strip()
    if not ok:
        out["_invalid"] = True
    return out


def _validate_correction(item: object, index: int,
                         language: str | None,
                         errors: list[str]) -> dict | None:
    path = f"output.corrections[{index}]"
    if not isinstance(item, dict):
        errors.append(f"{path}: must be an object, got "
                      f"{type(item).__name__}")
        return None
    ok = True
    unknown = sorted(set(item) - _CORRECTION_FIELDS)
    if unknown:
        errors.append(
            f"{path}: unknown field(s) "
            + ", ".join(repr(k[:64]) for k in unknown)
            + " (allowed: " + ", ".join(sorted(_CORRECTION_FIELDS))
            + ")")
        ok = False
    target = item.get("target_memory_id")
    if isinstance(target, bool) or not isinstance(target, int) \
            or target <= 0:
        errors.append(
            f"{path}.target_memory_id: must be a positive integer "
            f"(the [#id] shown in the prompt)")
        ok = False
    text = item.get("text")
    if not isinstance(text, str) or not text.strip():
        errors.append(f"{path}.text: must be a non-empty string")
        ok = False
        text = ""
    else:
        text = text.strip()
        cap = _text_cap(language)
        if len(text) > cap:
            errors.append(f"{path}.text: at most {cap} chars, "
                          f"got {len(text)}")
            ok = False
    kind = item.get("kind")
    if kind is not None and (not isinstance(kind, str)
                             or kind not in MEMORY_KINDS):
        errors.append(
            f"{path}.kind: must be one of "
            + "|".join(sorted(MEMORY_KINDS)))
        ok = False
    fact = _validate_optional_fact_fields(
        item, path, errors,
        ("entity", "fact_key", "subject_label", "correction_type",
         *_TIME_FIELDS, "time_precision"))
    if fact.pop("_invalid", False):
        ok = False
    if not ok:
        return None
    out = {"target_memory_id": int(target), "text": text}
    if kind is not None:
        out["kind"] = kind
    out.update(fact)
    return out


def _validate_memory(item: object, index: int,
                     language: str | None,
                     errors: list[str]) -> dict | None:
    path = f"output.memories[{index}]"
    if not isinstance(item, dict):
        errors.append(f"{path}: must be an object, got "
                      f"{type(item).__name__}")
        return None
    ok = True
    unknown = sorted(set(item) - _MEMORY_FIELDS)
    if unknown:
        errors.append(
            f"{path}: unknown field(s) "
            + ", ".join(repr(k[:64]) for k in unknown)
            + " (allowed: " + ", ".join(sorted(_MEMORY_FIELDS)) + ")")
        ok = False

    kind = item.get("kind")
    if kind is None:
        errors.append(f"{path}.kind: required field missing")
        ok = False
    elif not isinstance(kind, str) or kind not in MEMORY_KINDS:
        errors.append(
            f"{path}.kind: must be one of "
            + "|".join(sorted(MEMORY_KINDS)))
        ok = False

    text = item.get("text")
    if text is None:
        errors.append(f"{path}.text: required field missing")
        ok = False
        text = ""
    elif not isinstance(text, str):
        errors.append(f"{path}.text: must be a string, got "
                      f"{type(text).__name__}")
        ok = False
        text = ""
    else:
        text = text.strip()
        if not text:
            errors.append(f"{path}.text: must be non-empty")
            ok = False
        cap = _text_cap(language)
        if len(text) > cap:
            errors.append(f"{path}.text: at most {cap} chars, "
                          f"got {len(text)}")
            ok = False

    emotion = item.get("emotion")
    if emotion is not None:
        if not isinstance(emotion, str):
            errors.append(f"{path}.emotion: must be a string or null, "
                          f"got {type(emotion).__name__}")
            ok = False
            emotion = None
        else:
            emotion = emotion.strip() or None
            if emotion is not None and len(emotion) > MAX_EMOTION_CHARS:
                errors.append(
                    f"{path}.emotion: at most {MAX_EMOTION_CHARS} "
                    f"chars, got {len(emotion)}")
                ok = False
    if kind == "insight":
        emotion = None

    importance = item.get("importance", DEFAULT_IMPORTANCE)
    if (isinstance(importance, bool)
            or not isinstance(importance, (int, float))
            or not math.isfinite(importance)
            or not 0.0 <= float(importance) <= 1.0):
        errors.append(f"{path}.importance: must be a number in "
                      f"[0, 1]")
        ok = False
        importance = DEFAULT_IMPORTANCE

    fact = _validate_optional_fact_fields(
        item, path, errors,
        ("entity", "fact_key", "subject_label", "confidence",
         "update_reason", *_TIME_FIELDS, "time_precision"))
    if fact.pop("_invalid", False):
        ok = False
    # Multi-value slots must identify their subject (定稿 §2.1:
    # subject_id distinguishes two cats / two daughters); a label
    # is how the model names it, the backend registers/reuses the
    # stable subject_id. Without a label the fact cannot be told
    # apart from a sibling subject, so reject rather than guess.
    if fact.get("fact_key") in MULTI_VALUE_FACT_KEYS \
            and "subject_label" not in fact:
        errors.append(
            f"{path}.subject_label: required for multi-value "
            f"fact_key {fact['fact_key']}")
        ok = False

    if not ok:
        return None
    out = {
        "kind": kind,
        "text": text,
        "emotion": emotion,
        "importance": float(importance),
    }
    out.update(fact)
    return out


def parse_and_validate(raw: str, language: str | None = None) -> dict:
    """Strict-parse + schema-validate one raw LLM output."""
    return validate_consolidation(
        parse_consolidation_json(raw), language=language)


def result_hash(raw: str) -> str:
    """SHA-256 of a raw model output. The pending/applied records
    store only this hash — never the raw output itself."""
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


def idempotency_key(device_id: str, character_id: str,
                    source_letter_ids: list[int]) -> str:
    """Deterministic key for one consolidation job: same pair, same
    source letters and same extractor/prompt/schema versions =>
    same key, so a retry/replay is recognised and never re-applies.
    Any version bump (intentional re-extraction) yields a new key."""
    canonical = json.dumps(
        [device_id, character_id, sorted(int(i) for i in source_letter_ids),
         EXTRACTOR_VERSION, PROMPT_VERSION, SCHEMA_VERSION],
        ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def job_id_for(key: str) -> str:
    """Stable job id derived from the idempotency key (uuid5), so
    the pending record and the applied ledger name the same job."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL,
                          f"slowfriend-consolidation:{key}"))


def correction_prompt(errors: list[str],
                      language: str | None = None) -> str:
    """Suffix for the single correction retry: the validation
    errors plus the exact output contract, in the letters'
    language. The original task prompt precedes this; the invalid
    output itself is deliberately not echoed back."""
    detail = "\n".join(f"- {e}" for e in errors)
    kinds = "|".join(sorted(MEMORY_KINDS))
    entities = "|".join(sorted(ENTITIES))
    fact_keys = "|".join(sorted(FACT_KEYS))
    if language == EN:
        return (
            "\n\nYour previous output failed strict schema "
            "validation:\n" + detail + "\n"
            "Redo the task above and return ONLY one JSON object, "
            "no markdown fence, no prose before or after, exactly: "
            '{"memories": [{"kind": "' + kinds + '", "text": "...", '
            '"emotion": "..." or null, "importance": 0.0-1.0, '
            '"entity": "' + entities + '", "fact_key": "'
            + fact_keys + '", "subject_label": "..." or null, '
            '"confidence": "high|medium|low", "update_reason": '
            '"correction|new_period|temporary_change|contradiction|unknown", '
            '"valid_from": "YYYY-MM-DD" or null, "valid_to": null, '
            '"valid_until": null, "event_time": null, '
            '"time_precision": "exact|day|month|year|fuzzy"}], '
            '"corrections": [{"target_memory_id": 12, "text": "...", '
            '"correction_type": "correction"}], '
            '"persona_summary": "..."}. '
            f"At most {MAX_MEMORIES} memories, at most "
            f"{MAX_INSIGHTS} insight, at most {MAX_CORRECTIONS} "
            "corrections, no unknown fields anywhere, enum values "
            "only from the lists above."
        )
    return (
        "\n\n你上一次的输出未通过严格 Schema 校验：\n" + detail + "\n"
        "请重做上面的任务，只返回一个 JSON 对象，不要 markdown 代码围栏、"
        "不要任何前后文字，格式严格为："
        '{"memories": [{"kind": "' + kinds + '", "text": "...", '
        '"emotion": "..." 或 null, "importance": 0.0-1.0, '
        '"entity": "' + entities + '", "fact_key": "'
        + fact_keys + '", "subject_label": "..." 或 null, '
        '"confidence": "high|medium|low", "update_reason": '
        '"correction|new_period|temporary_change|contradiction|unknown", '
        '"valid_from": "YYYY-MM-DD" 或 null, "valid_to": null, '
        '"valid_until": null, "event_time": null, '
        '"time_precision": "exact|day|month|year|fuzzy"}], '
        '"corrections": [{"target_memory_id": 12, "text": "...", '
        '"correction_type": "correction"}], '
        '"persona_summary": "..."}。'
        f"最多 {MAX_MEMORIES} 条记忆、最多 {MAX_INSIGHTS} 条 insight、"
        f"最多 {MAX_CORRECTIONS} 条 corrections，"
        "任何层级都不许出现未知字段，枚举只能用上面列出的值。"
    )
