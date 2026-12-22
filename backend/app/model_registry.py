"""Multi-model registry + busy/idle schedule (operator request
2026-12-22).

One provider may host many models (several chat models, an
embedding model, a rerank model). Entries live in the
``llm.models_json`` setting as a JSON list; each entry:

  {id, provider, model, kind: chat|embedding|rerank, enabled,
   busy_enabled, idle_enabled, idle_start, idle_end}

``idle_start``/``idle_end`` are Beijing-time (Asia/Shanghai,
UTC+8, no DST) HH:MM bounds of the idle window (default
02:00-08:00, wrapping midnight allowed). A model with only
``idle_enabled`` checked is usable only inside its idle window:
generation work that would use it is deferred (queued, never
failed, never silently rerouted to a pricier busy-time model)
until the window opens; the scheduler then spreads the backlog
across passes (llm.idle_batch_limit). Crisis template replies
never touch this module.

Role assignment settings (empty = legacy provider/model fields):
  generation.entry / review.entry / embedding.entry /
  rerank.entry / crisis_judge1.entry / crisis_judge2.entry
  -> entry id from the registry.

Legacy behaviour is preserved exactly when models_json is empty
and no role entry is set: entries are synthesised from the
per-provider llm.<provider>.model fields for display only.
"""
import json
import re
from datetime import datetime, timedelta, timezone

from . import database

BEIJING = timezone(timedelta(hours=8))
KINDS = ("chat", "embedding", "rerank")
ROLES = ("generation", "review", "embedding", "rerank",
         "crisis_judge1", "crisis_judge2")
ROLE_KIND = {"generation": "chat", "review": "chat",
             "embedding": "embedding", "rerank": "rerank",
             "crisis_judge1": "chat", "crisis_judge2": "chat"}
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class RegistryError(ValueError):
    """models_json / role entry is invalid (admin 400 / fail-closed)."""


def _bool(value, default=True):
    if value is None:
        return default
    return value in (True, 1, "1", "true", "on")


def validate_entries(raw) -> list[dict]:
    """Validate + normalise a models_json payload (str or list)."""
    from .llm import PROVIDER_NAMES
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as e:
            raise RegistryError(f"llm.models_json is not valid JSON: {e}")
    if not isinstance(raw, list):
        raise RegistryError("llm.models_json must be a JSON list")
    if len(raw) > 64:
        raise RegistryError("llm.models_json: at most 64 model entries")
    out, seen = [], set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise RegistryError(f"model entry #{i} must be an object")
        provider = str(item.get("provider") or "").strip()
        model = str(item.get("model") or "").strip()
        kind = str(item.get("kind") or "chat").strip()
        if provider not in PROVIDER_NAMES:
            raise RegistryError(
                f"model entry #{i}: unknown provider {provider!r}")
        if not model or len(model) > 200:
            raise RegistryError(f"model entry #{i}: model id required")
        if kind not in KINDS:
            raise RegistryError(
                f"model entry #{i}: kind must be one of {KINDS}")
        entry_id = str(item.get("id") or "").strip() or \
            f"{provider}-{kind}-{i + 1}"
        if not _ID_RE.match(entry_id):
            raise RegistryError(f"model entry #{i}: bad id {entry_id!r}")
        if entry_id in seen:
            raise RegistryError(f"duplicate model entry id {entry_id!r}")
        seen.add(entry_id)
        idle_start = str(item.get("idle_start") or "02:00").strip()
        idle_end = str(item.get("idle_end") or "08:00").strip()
        for label, value in (("idle_start", idle_start),
                             ("idle_end", idle_end)):
            if not _TIME_RE.match(value):
                raise RegistryError(
                    f"model entry {entry_id}: {label} must be HH:MM")
        if idle_start == idle_end:
            raise RegistryError(
                f"model entry {entry_id}: idle window is empty")
        busy = _bool(item.get("busy_enabled"), True)
        idle = _bool(item.get("idle_enabled"), True)
        if not busy and not idle:
            raise RegistryError(
                f"model entry {entry_id}: enable busy and/or idle")
        out.append({
            "id": entry_id, "provider": provider, "model": model,
            "kind": kind, "enabled": _bool(item.get("enabled"), True),
            "busy_enabled": busy, "idle_enabled": idle,
            "idle_start": idle_start, "idle_end": idle_end,
        })
    return out


def list_entries() -> list[dict]:
    """Registry entries; synthesised legacy view when unconfigured.
    A corrupt stored value raises RegistryError (fail-closed for
    explicit role entries; callers that only display may catch)."""
    raw = database.get_setting("llm.models_json", "") or ""
    if raw.strip():
        return validate_entries(raw)
    from .llm import PROVIDER_NAMES, _provider_config
    out = []
    for pid in PROVIDER_NAMES:
        cfg = _provider_config(pid)
        if cfg["model"]:
            out.append({
                "id": f"{pid}-chat-legacy", "provider": pid,
                "model": cfg["model"], "kind": "chat",
                "enabled": cfg["enabled"], "busy_enabled": True,
                "idle_enabled": True, "idle_start": "02:00",
                "idle_end": "08:00", "legacy": True,
            })
    return out


def get_entry(entry_id: str) -> dict | None:
    for entry in list_entries():
        if entry["id"] == entry_id:
            return entry
    return None


def role_entry(role: str) -> dict | None:
    """Entry assigned to a role, or None for legacy resolution.
    Raises RegistryError when an entry id is set but missing or
    of the wrong kind — never silently falls back."""
    entry_id = (database.get_setting(f"{role}.entry", "") or "").strip()
    if not entry_id:
        return None
    entry = get_entry(entry_id)
    if entry is None:
        raise RegistryError(
            f"{role}.entry {entry_id!r} not found in llm.models_json")
    if entry["kind"] != ROLE_KIND[role]:
        raise RegistryError(
            f"{role}.entry {entry_id!r} is kind {entry['kind']!r}, "
            f"need {ROLE_KIND[role]!r}")
    return entry


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def is_idle(entry: dict, now: datetime | None = None) -> bool:
    """Is `now` inside the entry's Beijing idle window?"""
    now_bj = (now or datetime.now(timezone.utc)).astimezone(BEIJING)
    cur = now_bj.hour * 60 + now_bj.minute
    start, end = _minutes(entry["idle_start"]), _minutes(entry["idle_end"])
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end  # wraps midnight


def is_available(entry: dict, now: datetime | None = None) -> bool:
    if not entry.get("enabled", True):
        return False
    return entry["idle_enabled"] if is_idle(entry, now) \
        else entry["busy_enabled"]


def next_available(entry: dict,
                   now: datetime | None = None) -> datetime | None:
    """Next Beijing time the entry becomes usable (None if never:
    disabled, or neither period enabled — validation forbids the
    latter for stored entries)."""
    if not entry.get("enabled", True):
        return None
    now_bj = (now or datetime.now(timezone.utc)).astimezone(BEIJING)
    if is_available(entry, now_bj):
        return now_bj
    # Unavailable now: the next period boundary opens it.
    boundary = entry["idle_start"] if entry["idle_enabled"] \
        and not is_idle(entry, now_bj) else entry["idle_end"]
    h, m = (int(x) for x in boundary.split(":"))
    candidate = now_bj.replace(hour=h, minute=m, second=0, microsecond=0)
    if candidate <= now_bj:
        candidate += timedelta(days=1)
    return candidate


def idle_batch_limit() -> int:
    """Max letters generated per scheduler pass while the
    generation entry is idle-only, spreading the backlog across
    the idle window instead of one burst at window open."""
    try:
        value = int(database.get_setting("llm.idle_batch_limit", "20")
                    or 20)
    except ValueError:
        value = 20
    return max(1, min(500, value))
