"""Strict structured-output contract for memory consolidation (Batch 1 / L).

Design source: Slowfriend 记忆性格演化架构设计定稿 §3.2. The model may
only *propose* memories; nothing it returns becomes a memory or a
persona summary until it passes this deterministic schema.

Contract (schema_version ``consolidation-schema-v1``):

- Top level must be a JSON object with exactly the fields
  ``memories`` and ``persona_summary``. **Unknown fields are
  rejected** (not silently ignored) at every level, so a model
  inventing e.g. ``entity``/``fact_key``/``corrections`` ahead of the
  batch that defines them fails validation and is retried / queued
  instead of being half-applied.
- ``memories`` is a list of at most 5 items, at most 1 of kind
  ``insight``. Each item is an object with fields drawn only from
  ``kind`` / ``text`` / ``emotion`` / ``importance``:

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
EXTRACTOR_VERSION = "consolidation-extractor-v1"
PROMPT_VERSION = "consolidation-prompt-v1"
SCHEMA_VERSION = "consolidation-schema-v1"

MEMORY_KINDS = frozenset({
    "profile", "preference", "milestone", "progress", "note",
    "emotion", "insight",
})

MAX_MEMORIES = 5
MAX_INSIGHTS = 1
MAX_EMOTION_CHARS = 32
DEFAULT_IMPORTANCE = 0.6

_TOP_FIELDS = frozenset({"memories", "persona_summary"})
_MEMORY_FIELDS = frozenset({"kind", "text", "emotion", "importance"})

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
            + " (allowed: memories, persona_summary)")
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

    if errors:
        raise ConsolidationSchemaError(errors)
    return {"memories": memories_out, "persona_summary": summary}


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
            + " (allowed: kind, text, emotion, importance)")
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

    if not ok:
        return None
    return {
        "kind": kind,
        "text": text,
        "emotion": emotion,
        "importance": float(importance),
    }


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
    if language == EN:
        return (
            "\n\nYour previous output failed strict schema "
            "validation:\n" + detail + "\n"
            "Redo the task above and return ONLY one JSON object, "
            "no markdown fence, no prose before or after, exactly: "
            '{"memories": [{"kind": "' + kinds + '", "text": "...", '
            '"emotion": "..." or null, "importance": 0.0-1.0}], '
            '"persona_summary": "..."}. '
            f"At most {MAX_MEMORIES} memories, at most "
            f"{MAX_INSIGHTS} insight, no unknown fields anywhere."
        )
    return (
        "\n\n你上一次的输出未通过严格 Schema 校验：\n" + detail + "\n"
        "请重做上面的任务，只返回一个 JSON 对象，不要 markdown 代码围栏、"
        "不要任何前后文字，格式严格为："
        '{"memories": [{"kind": "' + kinds + '", "text": "...", '
        '"emotion": "..." 或 null, "importance": 0.0-1.0}], '
        '"persona_summary": "..."}。'
        f"最多 {MAX_MEMORIES} 条记忆、最多 {MAX_INSIGHTS} 条 insight，"
        "任何层级都不许出现未知字段。"
    )
