"""笔友 (Penpal) backend — FastAPI + SQLite. M0, backend only.

Slow letters with virtual pen pals (知己 confidants, never lovers):
a user writes a text-only letter (max 2000 chars) to a character;
the character replies once, on a schedule — account first letter in about a minute,
then free 3 days / member 1 day / premium first-of-day 12 hours
(account-level). Unlimited active pen pals; daily caps free 1 /
member 2 / premium 3, at most 1/day to the same pen pal. In-transit
letters stay unread until due and never block sending within caps.
Member archive ticket 1/30 days (hold max 2), premium archive
unlimited; expedite member 1/month, premium 2/month.

Email registration takes a birth date (strict YYYY-MM-DD) and
refuses anyone under 18 on the day of registration (age_under_18);
a missing birth date is refused outright (birth_date_required) —
the legacy age-only registration path is closed for new devices.
The birth date is encrypted at rest and never returned — APIs only
ever expose an `is_adult` flag. Anonymous device auth with neither
age nor birth date creates a read-only browsing device (age NULL);
the 18+ gate applies at email registration. Already-registered
accounts are never re-gated. Paid tiers come only from
store-verified subscriptions (Google Play / App Store, see
app/billing.py); without one a device is on the free tier. Prices
live in the stores, never on this server.

Crisis protocol (see crisis.py): a user letter with explicit
self-harm / suicidal expression is expedited to a same-day reply,
the send response carries crisis resources immediately, and the
reply is a fixed human-reviewed template with regional hotlines —
never free-form LLM output. Only an aggregate counter is recorded.

Anonymous browsing is READ-ONLY: an anonymous device can look around
but cannot send letters (403 anonymous_letter_forbidden) and earns no
points. Only email-registered accounts write, collect points and hold
relationships; unregistered users pick a virtual-world name at
registration, and data from the anonymous trial period migrates into
the email account once (see merge_device_data). Unverified email
accounts can still send — verification only gates password
change / recovery.

All API keys live in the SQLite settings table (admin console /admin).
User content (letters / memories / persona summaries) is encrypted at
rest (see crypto.py); the admin console only ever sees aggregate
numbers, never user text. A reply is only 'replied' when the LLM
actually generated and stored it — without an LLM key, letters stay
queued (never a fake reply).
"""
import hashlib
import hmac
import logging
import math
import os
import re
import threading
import time
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from . import (account_deletion, admin, billing, crisis,
               crisis_intent, database,
               email_auth, evolution, public_pages, scheduler, tombstones)
from .auth import (
    get_current_device, get_optional_device, issue_token, verify_token,
)
from .characters import (
    BY_ID, CHARACTERS, PHOTO_FILES, UNLOCK_ORDER, enclosed_photo_catalog,
    public_character,
)
from .content_filter import MAX_RAW_CHARS, contains_banned, validate_user_letter
from .lang import detect_language
from .errors import (
    ApiError,
    http_exception_handler,
    validation_exception_handler,
)
from .llm import list_llm_providers
from .membership import (delivery_stage, delivery_stage_text_en,
                         expected_reply_at, reply_due_at, tier_for)
from .replies import deliver_crisis_reply, process_due_replies

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    database.init_db()
    # Reply scheduler (Bug 1 fix): in-process daemon thread, first pass
    # immediately (clears the backlog of already-due letters), then
    # hourly. Stopped on shutdown; a pass never blocks startup — the
    # first pass runs in the thread, not here.
    scheduler.start_scheduler()
    try:
        yield
    finally:
        scheduler.stop_scheduler()


app = FastAPI(title="笔友 Penpal API", version="0.1.0", lifespan=lifespan)
# Error responses keep their existing `detail` + status, and gain a
# stable top-level `code` (see app/errors.py) for app-side localisation.
app.add_exception_handler(HTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_exception_handler)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(admin.router)
app.include_router(billing.router)

# Request-body size cap (prelaunch A2): the only upload endpoint is
# the admin character-zip import (own 20MB streaming cap in the
# handler, exempted below); otherwise the largest legitimate
# payload is a max-length letter
# (8000 raw chars; even fully \uXXXX-escaped JSON that is ~48KB),
# so 64KB leaves headroom for every real request while refusing
# whitespace-padded or otherwise bloated bodies before JSON parsing,
# validation or any handler runs. Enforced on the streamed bytes,
# not just Content-Length, so chunked bodies are capped too.
MAX_REQUEST_BODY_BYTES = 64 * 1024


class RequestBodySizeLimitMiddleware:
    """Pure-ASGI body cap: 413 request_too_large past the limit,
    otherwise the buffered body is replayed downstream unchanged."""

    def __init__(self, app, max_bytes: int = MAX_REQUEST_BODY_BYTES):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") in (
                "GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        if (scope.get("method") == "POST" and scope.get("path")
                == "/api/v1/admin/characters/import-zip"):
            # Sole upload route: pass the stream through untouched;
            # the handler enforces its own 20MB cap while streaming
            # (after admin auth), so no 20MB buffer sits here and
            # every other route keeps the 64KB cap.
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length")
        if declared is not None:
            try:
                too_large = int(declared) > self.max_bytes
            except ValueError:
                too_large = False
            if too_large:
                await self._reject(scope, receive, send)
                return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            body.extend(message.get("body") or b"")
            if len(body) > self.max_bytes:
                await self._reject(scope, receive, send)
                return
            if not message.get("more_body"):
                break
        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request",
                        "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)

    async def _reject(self, scope, receive, send):
        response = JSONResponse(
            status_code=413,
            content={"code": "request_too_large",
                     "detail": "request body too large"})
        await response(scope, receive, send)


app.add_middleware(RequestBodySizeLimitMiddleware)


@app.middleware("http")
async def tombstone_fail_closed_gate(request: Request, call_next):
    """Fail-closed latch (dual-review P1): a committed tombstone
    whose erase AND isolation both failed may leave its target
    usable, so normal API traffic is refused until a replay
    confirms every committed record erased or isolated. Health
    and the web account-deletion retry stay reachable — the
    retry is what settles the committed tombstone."""
    if tombstones.fail_closed_reason() is not None:
        path = request.url.path
        allowed = path in ("/api/v1/health",
                           "/api/v1/account-deletion",
                           "/api/v1/account-deletion/request-code",
                           "/privacy", "/delete-account")
        if path.startswith("/api/") and not allowed:
            logger.error(
                "fail-closed gate refusing %s %s: %s",
                request.method, path,
                tombstones.fail_closed_reason())
            return JSONResponse(
                status_code=503,
                content={"code": "deletion_pending",
                         "detail": "服务暂时不可用，请稍后再试"})
    return await call_next(request)


# ---------- official website (built into the image) ----------
#
# The static site in website/ is built by the Docker image build
# (backend/Dockerfile stage 1) into app/static/website and served
# here, so one container + one Tunnel serves slowfriend.app (site),
# www (site) and api.slowfriend.app (API) — no separate Pages deploy.
# /privacy and /delete-account below stay as-is and resolve on every
# host. In a dev checkout without a built site, / keeps its old
# behaviour (redirect to /admin); the api.* host always redirects,
# so existing bookmarks/tooling on api.slowfriend.app/ are unchanged.
WEBSITE_DIR = Path(__file__).resolve().parent / "static" / "website"
_WEBSITE_FILES = {
    "styles.css": "text/css",
    "app.js": "text/javascript",
    "favicon.svg": "image/svg+xml",
}
_WEBSITE_PHOTO_RE = re.compile(r"^[A-Z]{2}\d{2}\.jpg$")


def _website_file(*parts: str) -> Path | None:
    path = WEBSITE_DIR.joinpath(*parts)
    return path if path.is_file() else None


@app.get("/", include_in_schema=False)
def root(request: Request):
    host = (request.headers.get("host") or "").split(":")[0].lower()
    index = _website_file("index.html")
    if index is None or host.startswith("api."):
        return RedirectResponse("/admin", status_code=302)
    return FileResponse(
        index, media_type="text/html",
        headers={"Cache-Control": "public, max-age=300"})


def _website_asset(filename: str, max_age: int = 86400):
    # Explicit routes below (no /{filename} catch-all) so /admin,
    # /privacy and /delete-account keep matching their own handlers.
    path = _website_file(filename)
    if path is None:
        raise ApiError(404, "not_found", "not found")
    return FileResponse(
        path, media_type=_WEBSITE_FILES[filename],
        headers={"Cache-Control": f"public, max-age={max_age}"})


# styles.css / app.js use fixed (unhashed) URLs, so keep their cache
# short like the homepage; a new deploy must not pair a fresh index
# with day-old CSS/JS.
@app.get("/styles.css", include_in_schema=False)
def website_styles():
    return _website_asset("styles.css", max_age=300)


@app.get("/app.js", include_in_schema=False)
def website_script():
    return _website_asset("app.js", max_age=300)


@app.get("/favicon.svg", include_in_schema=False)
def website_favicon():
    return _website_asset("favicon.svg")


@app.get("/assets/photos/{filename}", include_in_schema=False)
def website_photo(filename: str):
    # Public AI-labelled avatars copied into the site at build time
    # (same files as /static/photos/<id>/avatar.jpg, which stays the
    # app-facing URL). Strict filename shape = traversal guard.
    if not _WEBSITE_PHOTO_RE.match(filename):
        raise ApiError(404, "not_found", "not found")
    path = _website_file("assets", "photos", filename)
    if path is None:
        raise ApiError(404, "not_found", "not found")
    return FileResponse(
        path, media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/data/characters.json", include_in_schema=False)
def website_characters():
    path = _website_file("data", "characters.json")
    if path is None:
        raise ApiError(404, "not_found", "not found")
    return FileResponse(
        path, media_type="application/json",
        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/admin", include_in_schema=False)
def admin_page():
    path = Path(__file__).resolve().parent / "admin.html"
    return FileResponse(path, media_type="text/html")


# ---------- character photos (shipped inside the image) ----------

# Photos live in the image at backend/app/static/photos/<PID>/<file>.jpg
# — NOT in the /app/data volume (a volume mount would hide/erase them).
# URLs are relative (/static/photos/<id>/avatar.jpg); the app prepends
# its built-in base URL. Filenames are immutable per release, so a
# 1-day public cache is safe; unknown ids / filenames 404.
PHOTOS_DIR = Path(__file__).resolve().parent / "static" / "photos"

# P2 layered photos: the avatar stays public (pen-pal listings need
# it); life / candid photos are served only via a signed, expiring
# URL handed out when that layer is open for the requesting user
# (enclosed with a reply, or grandfathered by reply count). Guessing
# /static/photos/US01/life3.jpg no longer bypasses the layering.
_PHOTO_URL_TTL_DAYS = 7
_photo_secret_cache: bytes | None = None


def _photo_secret() -> bytes:
    """Domain-separated subkey: HMAC(jwt_secret, label), never the
    raw JWT secret itself, so a photo-URL leak cannot be turned
    into token forgery (review 2026-12-21 P1)."""
    global _photo_secret_cache
    if _photo_secret_cache is None:
        _photo_secret_cache = hmac.new(
            database.get_or_create_jwt_secret().encode(),
            b"photo-url-signing", hashlib.sha256).digest()
    return _photo_secret_cache


def _sign_photo_url(path: str) -> str:
    """Sign a /static/photos/... path (avatar passes through public)."""
    if path.endswith("/avatar.jpg"):
        return path
    # Day-rounded expiry: the same signed URL all day, so image
    # caches hit across refreshes instead of re-downloading.
    exp = (int(time.time()) // 86400 + _PHOTO_URL_TTL_DAYS) * 86400
    sig = hmac.new(
        _photo_secret(), f"{path}:{exp}".encode(),
        hashlib.sha256,
    ).hexdigest()[:32]
    return f"{path}?exp={exp}&sig={sig}"


def _photo_signature_valid(character_id: str, filename: str,
                           exp: int | None, sig: str | None) -> bool:
    if not exp or not sig or exp < int(time.time()):
        return False
    path = f"/static/photos/{character_id}/{filename}"
    expected = hmac.new(
        _photo_secret(), f"{path}:{exp}".encode(),
        hashlib.sha256,
    ).hexdigest()[:32]
    return hmac.compare_digest(expected, sig)


def _photo_open_for(device_id: str, character_id: str,
                    filename: str) -> bool:
    """Per-user layer check (review2 P1): enclosed to THIS user, or
    grandfathered by their (non-crisis) reply count."""
    char = BY_ID.get(character_id) or {"id": character_id}
    entry = next((e for e in enclosed_photo_catalog(char)
                  if e["filename"] == filename), None)
    if entry is None:
        return False
    return entry["photo_id"] in database.sent_photo_ids(
        device_id, character_id)


@app.get("/static/photos/{character_id}/{filename}", include_in_schema=False)
def character_photo(character_id: str, filename: str,
                    exp: int | None = None, sig: str | None = None,
                    device_id: str | None = Depends(get_optional_device)):
    if not re.fullmatch(r"[A-Z]{2}\d{2}", character_id):
        raise ApiError(404, "photo_not_found", "photo not found")
    if filename not in PHOTO_FILES:
        raise ApiError(404, "photo_not_found", "photo not found")
    char = database.get_character(character_id)
    if char is not None and char.get("listing_status") == "draft":
        # Unpublished pen pals are invisible, avatar included —
        # a guessed /static/photos/US07/avatar.jpg must not leak
        # a draft import before the editor sets it ready.
        raise ApiError(404, "photo_not_found", "photo not found")
    path = PHOTOS_DIR / character_id / filename
    if not path.is_file():
        # Zip-imported pen pals keep photos in the data volume.
        from .config import settings as _settings
        path = _settings.DATA_DIR / "photos" / character_id / filename
    if character_id not in BY_ID and not path.is_file():
        raise ApiError(404, "photo_not_found", "photo not found")
    if not path.is_file():
        raise ApiError(404, "photo_not_found", "photo not found")
    if filename == "avatar.jpg":
        return FileResponse(
            path, media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=86400"})
    # Life/candid layers are per-user entitlements, not shareable
    # links: a forwarded signed URL alone grants nothing — the
    # request must carry the entitled user's bearer token.
    if not _photo_signature_valid(character_id, filename, exp, sig):
        raise ApiError(403, "photo_locked",
                       "this photo layer has not been opened yet")
    if device_id is None:
        raise ApiError(401, "missing_token", "missing bearer <redacted>")
    if not _photo_open_for(device_id, character_id, filename):
        raise ApiError(403, "photo_locked",
                       "this photo layer has not been opened yet")
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=86400"},
    )


# ---------- schemas ----------

class DeviceAuthIn(BaseModel):
    device_id: str = Field(..., min_length=1, max_length=128)
    # `age` is accepted in the schema only so old clients get a
    # stable birth_date_required error instead of a 422; an age
    # number alone never registers a new device.
    age: int | None = Field(None, ge=1, le=120)
    # birth_date (18+ gate, wins over age). Neither age nor
    # birth_date = anonymous read-only browsing device.
    birth_date: str | None = None
    emergency_contact: str | None = Field(None, max_length=128)
    # P2 postmark region reported by the system locale (country +
    # province/state only, never a precise city). Fills only while
    # unset; an account-page setting always wins.
    region_country: str | None = Field(None, max_length=2)
    region_state: str | None = Field(None, max_length=64)


class LetterIn(BaseModel):
    character_id: str
    # The language caps (2000 zh / 6000 en non-whitespace chars) are
    # enforced by validate_user_letter so they return 400
    # letter_too_long, not Pydantic's 422. max_length here is only
    # the raw-length backstop (prelaunch A2): text past
    # MAX_RAW_CHARS including whitespace — e.g. whitespace padding
    # around a short letter — is refused at the schema boundary
    # (422), and validate_user_letter enforces the same raw cap for
    # direct callers. The 64KB body middleware bounds it earlier
    # still for very large payloads (413).
    text: str = Field(..., min_length=1, max_length=MAX_RAW_CHARS)


class MemoryPatchIn(BaseModel):
    text: str | None = Field(None, max_length=1000)
    kind: str | None = None
    importance: float | None = Field(None, ge=0.0, le=1.0)
    disabled: bool | None = None


class MemorySettingsIn(BaseModel):
    character_id: str
    disabled_all: bool | None = None
    # Batch 4 cloud-embedding switch (定稿 §4). Optional so old
    # clients sending only disabled_all keep working.
    embedding_enabled: bool | None = None
    keep_existing_embeddings: bool = False


class ProcessDueIn(BaseModel):
    date: str | None = None  # "YYYY-MM-DD"; test/simulation override, default today


class ReferralIn(BaseModel):
    referred_device_id: str = Field(..., min_length=1, max_length=128)


class RegisterIn(BaseModel):
    email: str
    password: str = Field(..., min_length=1, max_length=128)
    age: int | None = Field(None, ge=1, le=120)
    # Birth date (YYYY-MM-DD, REQUIRED): the 18+ gate is computed
    # from it. `age` alone no longer registers (birth_date_required);
    # the field stays so old clients get that stable code, not a 422.
    birth_date: str | None = None
    captcha_token: str | None = None
    captcha_text: str | None = None
    # Virtual-world name (required at registration): 1-20 chars,
    # Chinese / letters / digits only. This is NOT a real name and is
    # never identity-checked; pen pals address the user by it.
    # Length/charset are enforced by _validate_display_name (400
    # invalid_display_name), not by Pydantic, so the error stays the
    # stable code instead of a generic 422.
    display_name: str
    # Anonymous device whose data migrates into this new email account
    # (letters / points / relationships / unlocks). After the merge the
    # anonymous device is retired — the email account is the only
    # identity from then on.
    device_id: str | None = None
    # Anonymous bearer token for the same device (proves ownership);
    # wins over device_id when both are given.
    device_token: str | None = None


class LoginEmailIn(BaseModel):
    email: str
    password: str = Field(..., min_length=1, max_length=128)
    # Anonymous device whose data should be merged into this email
    # account on login (one-time migration, anonymous device retired;
    # see RegisterIn).
    device_id: str | None = None
    device_token: str | None = None


class DisplayNameIn(BaseModel):
    display_name: str  # validated by _validate_display_name (see RegisterIn)


class RegionIn(BaseModel):
    # Country (ISO alpha-2) + province/state for postmarks. Both may
    # be null to clear. Never a precise city.
    region_country: str | None = Field(None, max_length=2)
    region_state: str | None = Field(None, max_length=64)


class SendCodeIn(BaseModel):
    email: str
    purpose: str = "verify"
    captcha_token: str | None = None
    captcha_text: str | None = None


class VerifyIn(BaseModel):
    email: str
    code: str


class ChangePasswordIn(BaseModel):
    current_password: str | None = None
    code: str | None = None
    new_password: str = Field(..., min_length=1, max_length=128)


class ForgotPasswordIn(BaseModel):
    email: str


class ResetPasswordIn(BaseModel):
    email: str
    code: str
    new_password: str


class DeleteAccountIn(BaseModel):
    """In-app deletion: bearer token + password re-auth + typed
    confirmation. The app sends confirm="DELETE" after its own
    warning dialog; the server checks it independently."""
    password: str
    confirm: str


class WebDeleteAccountIn(BaseModel):
    """Web deletion (/delete-account page): email + password OR an
    emailed deletion code, plus typed confirmation."""
    email: str
    password: str | None = None
    code: str | None = None
    confirm: str = Field(..., min_length=1, max_length=128)


# ---------- helpers ----------

def _device_plan(device_id: str) -> tuple[dict, dict]:
    """Device + its entitled tier. The tier comes from the
    subscriptions table (billing.current_tier) — devices.plan is
    only a cache and is never trusted here, so a stale or tampered
    cache value grants nothing."""
    device = database.get_device(device_id)
    plan = billing.current_tier(device_id)
    if device is not None:
        device = {**device, "plan": plan}
    return device, tier_for(plan)


def _write_eligibility(device_id: str, char: dict, plan: str) -> dict:
    """The ONE server-side write gate, shared by sending a letter
    and the legacy switch endpoint: its target must be exactly as
    writable as a send target. Active pen pals are unlimited.

    Writable means any of: an established contact (communicated,
    permanent), an existing unlock ticket / premium access
    (points & invite permanent; member/premium choice re-locks
    uncommunicated after expiry — unlocked_character_ids owns
    that rule), or listing in the current issue / its 7-day grace
    window (retired listings do not open). Premium redeems past
    issues; it does not open a pen pal who has never been
    published — an explicit ticket or the default set still
    counts there. Materialises points/invite entitlement first
    so an archive redeem earned but not yet read still counts.
    """
    character_id = char["id"]
    database.evaluate_unlocks(device_id, grant=True)
    issue = database.issue_status_by_character().get(character_id) or {}
    issue_status = issue.get("issue_status", "unpublished")
    communicated = character_id in database.communicated_character_ids(
        device_id)
    unlocked = character_id in database.unlocked_character_ids(
        device_id, plan)
    listed_open = (
        issue_status in ("current", "grace")
        and char.get("listing_status") not in ("draft", "retired"))
    if issue_status == "unpublished" and not communicated:
        unlocked = bool(
            character_id in database.unlock_sources(device_id)
            or char.get("unlocked_by_default"))
    return {
        "allowed": bool(communicated or unlocked or listed_open),
        "issue_status": issue_status,
        "communicated": communicated,
        "unlocked": unlocked,
        "listed_open": listed_open,
    }


def _require_write_eligible(device_id: str, char: dict, plan: str,
                            extra: dict | None = None) -> dict:
    """Raise the send path's exact 403 when `char` is not writable
    by this account (see _write_eligibility)."""
    eligibility = _write_eligibility(device_id, char, plan)
    if not eligibility["allowed"]:
        raise ApiError(
            403, "character_not_in_current_issue",
            "this pen pal is not in the current issue; redeem a past "
            "issue pen pal with points, an invitation milestone, "
            "a member archive ticket, or premium before writing",
            extra=extra)
    return eligibility


def _unlock_context(device_id: str) -> dict:
    """Everything the character list / detail needs to explain, per
    pen pal, whether they are open and exactly how they open (P2):
    points queue (covers every non-default pen pal), referral acceleration,
    member archive tickets, premium all-open, communicated never
    re-locks. One computation per request, shared by all 21 rows."""
    plan = billing.current_tier(device_id)
    tier = tier_for(plan)
    # Points/referral entitlement is granted on read for registered
    # accounts (same as GET /unlocks); anonymous stays read-only.
    entitled = database.evaluate_unlocks(
        device_id, grant=_is_registered(device_id))
    points = database.points_balance(device_id)
    refs = database.referral_count(device_id)
    return {
        "plan": plan,
        "tier": tier,
        "unlocked": set(database.unlocked_character_ids(device_id, plan)),
        "sources": database.unlock_sources(device_id),
        "communicated": set(database.communicated_character_ids(device_id)),
        "entitled": entitled,
        "points": points,
        "referral_count": refs,
        "member_choice_remaining":
            database.entitlement_state(device_id, plan)["archive_tickets"],
        "entitlement": database.entitlement_state(device_id, plan),
        "reply_counts": database.reply_counts_by_character(device_id),
        "sent_photos": database.sent_photos_by_character(device_id),
        # Monthly issue: per-character current/grace/archive state
        # from the server clock (unified Asia/Shanghai).
        "issue_status": database.issue_status_by_character(),
        # Per-character relationship status (active is unlimited;
        # legacy paused rows reactivate on write).
        "relationships": {
            r["character_id"]: r["status"]
            for r in database.list_relationships(
                device_id, include_expired_ended=True)},
    }


def _character_unlock_fields(char: dict, ctx: dict) -> dict:
    """Unlock state + open paths for one character (P2 §10.3 item 2).
    `can_open_now` is the member-choice button; `open_paths` says
    exactly what remains on the points queue for everyone else."""
    cid = char["id"]
    unlocked = cid in ctx["unlocked"]
    if char.get("unlocked_by_default"):
        source = "default"
    elif cid in ctx["sources"]:
        source = ctx["sources"][cid]
    elif ctx["plan"] == "premium" and unlocked:
        source = "premium"
    elif cid in ctx["communicated"]:
        source = "communicated"
    else:
        source = None
    # Member archive-ticket availability: 1 ticket / 30 days of
    # membership, hold at most 2; spend 1 for a permanent redeem.
    # Premium archive is unlimited.
    remaining = ctx.get("member_choice_remaining")
    issue = ctx.get("issue_status", {}).get(cid) or {}
    issue_status = issue.get("issue_status", "unpublished")
    communicated = cid in ctx["communicated"]
    # Writing is allowed by any of: an existing unlock ticket, an
    # established contact (communicated, permanent), or being listed
    # in the current issue / its 7-day grace window. Retired pen pals
    # keep contacts/tickets but a listing no longer opens them.
    # Premium access opens the archive, not the future: a pen pal
    # who has never been published stays shut for premium too (an
    # explicit ticket/contact/default still counts).
    premium_only_unpublished = bool(
        issue_status == "unpublished" and unlocked
        and source == "premium" and not communicated)
    can_write = bool(
        communicated or (
            unlocked and not premium_only_unpublished) or (
            issue_status in ("current", "grace")
            and char.get("listing_status") not in ("draft", "retired")))
    # Tickets only redeem archive pen pals: current/grace listing
    # already grants writing, so spending there would waste a ticket.
    member_choice_available = bool(
        not unlocked
        and issue_status == "archive"
        and char.get("listing_status") not in ("draft", "retired")
        and ctx["tier"]["can_choose_open"]
        and (ctx["plan"] == "premium"
             or (remaining is not None and remaining > 0)))
    queue = database.points_unlock_queue()
    queue_index = queue.index(cid) if cid in queue else None
    entitled_n = len(ctx["entitled"])
    points_threshold = None
    points_remaining = None
    if (queue_index is not None and issue_status == "archive"
            and not can_write):
        # Points redeem archive pen pals only; current/grace listing
        # already grants writing, so no points hint there.
        points_threshold = database.points_unlock_threshold(queue_index)
        points_remaining = max(0, points_threshold - ctx["points"])
    return {
        "unlocked": unlocked,
        "unlock_state": "open" if unlocked else "locked",
        "unlock_source": source if unlocked else None,
        # Monthly issue fields (additive; old clients ignore them).
        "issue_status": issue_status,
        "issue_key": issue.get("issue_key"),
        "is_new_in_issue": bool(issue.get("is_new")),
        "is_resident": bool(issue.get("is_resident")),
        "communicated": communicated,
        "relationship_status": ctx.get("relationships", {}).get(cid),
        "active_character_ids": sorted(
            c for c, st in ctx.get("relationships", {}).items()
            if st == "active"),
        "max_active_characters": ctx["tier"]["max_active_characters"],
        "can_write": can_write,
        "can_open_now": member_choice_available,
        "open_paths": {
            "points_threshold": points_threshold,
            "points_remaining": points_remaining,
            "queue_position": (
                max(0, queue_index - entitled_n + 1)
                if queue_index is not None and issue_status == "archive"
                and not can_write else None),
            "member_choice": member_choice_available,
            "member_choice_remaining": remaining,
            "archive_tickets": remaining,
            "archive_ticket_cap": database.ARCHIVE_TICKET_CAP,
            "premium_all_open": bool(ctx["tier"]["all_characters_open"]),
            # Archive redeem paths are the existing unlock paths:
            # points/referral/member tickets (permanent), premium.
            "archive_redeem": bool(
                issue_status == "archive" and not can_write),
        },
    }


def _public_character_for(char: dict, ctx: dict,
                          lang: str | None = None) -> dict:
    cid = char["id"]
    out = {
        **public_character(
            char, lang=lang,
            opened_photo_ids=ctx["sent_photos"].get(cid, []),
            reply_count=ctx["reply_counts"].get(cid, 0),
            sign_url=_sign_photo_url,
        ),
        **_character_unlock_fields(char, ctx),
    }
    # Archive/unpublished detail lock: free/member browsing a past
    # issue (or a not-yet-published pen pal) gets the 名录卡 fields
    # only — the character list/detail must not leak what the
    # archive endpoint withholds. Premium, communicated and
    # redeemed (unlocked) pen pals keep full detail; current/grace
    # listings are full for everyone.
    # Premium opens the archive, not the future: an unpublished
    # pen pal's detail stays locked for premium-only access too
    # (review P1). An explicit right — default seat, a stored
    # ticket (points/referral/choice) or an established contact —
    # keeps full detail on every tier.
    explicit_right = bool(
        out["communicated"]
        or out["unlock_source"] not in (None, "premium"))
    if out["issue_status"] == "unpublished":
        detail_locked = not explicit_right
    elif out["issue_status"] == "archive":
        detail_locked = bool(
            ctx["plan"] != "premium"
            and not out["communicated"] and not out["unlocked"])
    else:
        detail_locked = False
    out["detail_locked"] = detail_locked
    if detail_locked:
        for field in ("personality", "personality_en", "writing_style",
                      "writing_style_en", "appearance", "work_content"):
            out[field] = None
        out["hobbies"] = []
        out["hobbies_en"] = []
        out["topics"] = []
        out["topics_en"] = []
    return out


def _public_letter(letter: dict, plan: str = "free") -> dict:
    """Public view of a letter.

    Read times: `user_read_at` is when the user first opened an AI
    reply (first call only, never overwritten); `character_read_at` is
    when the character 'read' the user's letter, derived when the reply
    was generated (replied_at minus up to 3h, clamped inside
    [sent, replied], minute precision — never a faked exact second).
    `read_at` is the legacy alias of `user_read_at`, kept for
    backward compatibility. Old rows read NULL for both — normal.

    Delivery: user letters carry `expected_reply_at` (ISO 8601
    timestamp, from the same reply_due_at rule used at send time —
    account first letter ~1 minute, then free +3 days /
    member+premium +1 day, each measured from that letter's arrival)
    and
    `delivery_stage` / `delivery_stage_text`, derived from real state
    (sent time, due date, whether a reply was generated, now). AI
    replies carry None for all three.
    """
    is_user = letter["direction"] == "user"
    exp_reply = None
    stage = stage_text = stage_text_en = None
    if is_user:
        if letter.get("reply_due_at"):
            exp_reply = letter["reply_due_at"]
        else:
            try:
                sent_dt = datetime.fromisoformat(
                    str(letter["created_at"]).replace("Z", "+00:00"))
                if sent_dt.tzinfo is None:
                    sent_dt = sent_dt.replace(tzinfo=timezone.utc)
                exp_reply = expected_reply_at(
                    sent_dt, plan, bool(letter.get("is_account_first"))
                ).isoformat()
            except (ValueError, TypeError):
                exp_reply = None
        char = database.get_character(letter["character_id"])
        stage, stage_text = delivery_stage(
            letter.get("created_at"),
            letter.get("reply_due_at"),
            letter.get("status") == "replied",
            city=(char or {}).get("city") or "",
            name=(char or {}).get("name") or "",
        )
        stage_text_en = delivery_stage_text_en(
            stage,
            city=(char or {}).get("city_en") or "",
            name=(char or {}).get("name") or "",
        )
    enclosed = letter.get("enclosed_photo")
    if isinstance(enclosed, dict) and enclosed.get("photo_url"):
        enclosed = {**enclosed,
                    "photo_url": _sign_photo_url(enclosed["photo_url"])}
    elif not isinstance(enclosed, dict):
        enclosed = None
    return {
        "id": letter["id"],
        "character_id": letter["character_id"],
        "direction": letter["direction"],
        "text": letter["text"],
        # P2: photo enclosed with this reply (null when none travelled)
        # + postmark place snapshots from send time.
        "enclosed_photo": enclosed,
        "sender_place": letter.get("sender_place"),
        "sender_country": letter.get("sender_country"),
        "recipient_place": letter.get("recipient_place"),
        "recipient_country": letter.get("recipient_country"),
        "status": letter["status"],
        "reply_due_at": letter.get("reply_due_at"),
        "expedited_at": letter.get("expedited_at"),
        "expected_reply_at": exp_reply,
        "delivery_stage": stage,
        "delivery_stage_text": stage_text,
        "delivery_stage_text_en": stage_text_en,
        "is_first": bool(letter.get("is_first")),
        "ai_generated": bool(letter.get("ai_generated")),
        "ai_label": "AI 生成" if letter.get("ai_generated") else None,
        "read_at": letter.get("read_at"),
        "user_read_at": letter.get("user_read_at"),
        "character_read_at": letter.get("character_read_at"),
        "created_at": letter["created_at"],
        "replied_at": letter.get("replied_at"),
    }


# ---------- health / auth ----------

@app.get("/api/v1/health")
def health():
    providers = [p["id"] for p in list_llm_providers() if p["configured"]]
    return {
        "status": "ok",
        "version": app.version,
        # Deploy verification: the image tag / commit actually
        # running, injected via env (compose PENPAL_BUILD_SHA=
        # ${IMAGE_TAG}, or baked into the image by CI). "unknown"
        # when neither is set — never guessed.
        "build_sha": (os.environ.get("PENPAL_BUILD_SHA", "").strip()
                      or os.environ.get("IMAGE_TAG", "").strip()
                      or "unknown"),
        "port": 7000,
        "billing": {
            "google_configured": billing.google_configured(),
            "apple_configured": billing.apple_configured(),
        },
        "providers_configured": providers,
        "reply_scheduler": scheduler.scheduler_status(),
    }


def _resolve_registration_age(
    birth_date: str | None, age: int | None,
) -> tuple[int | None, str | None, str]:
    """Resolve the effective age for a new registration.

    Returns (age, birth_date_iso, age_source). `birth_date` is
    REQUIRED for new registration: strict YYYY-MM-DD, never a
    future date, and the registrant must be 18+ on the day of
    registration (whole years — the birthday must already have
    passed this year). Failures raise ApiError with stable codes
    (birth_date_required / invalid_birth_date /
    birth_date_in_future / age_under_18). An `age` number without
    a birth date is refused (birth_date_required) — the legacy
    age-only path is closed. Anonymous browsing does NOT go
    through here (see auth_device).
    """
    if birth_date is not None:
        try:
            born = database.parse_birth_date(birth_date)
        except ValueError as e:
            if "future" in str(e):
                raise ApiError(
                    400, "birth_date_in_future", "出生日期不能是未来日期",
                ) from e
            raise ApiError(
                400, "invalid_birth_date",
                "出生日期格式不正确，请使用 YYYY-MM-DD",
            ) from e
        effective_age = database.age_from_birth_date(born)
        if effective_age < database.ADULT_AGE:
            raise ApiError(
                400, "age_under_18",
                "不符合使用条件，必须年满 18 周岁才能使用本软件",
            )
        if effective_age > 120:
            raise ApiError(
                400, "invalid_birth_date",
                "出生日期格式不正确，请使用 YYYY-MM-DD",
            )
        return effective_age, born.isoformat(), "birth_date"
    raise ApiError(
        400, "birth_date_required",
        "请填写出生日期，必须年满 18 周岁才能注册",
    )


@app.post("/api/v1/auth/device")
def auth_device(body: DeviceAuthIn):
    device_id = body.device_id.strip()
    # H4: a device already bound to an email account never gets a
    # token from a bare device_id — knowing the id is not proof of
    # ownership. The owner must use email login instead.
    if database.get_user_by_device(device_id) is not None:
        raise ApiError(
            403, "device_email_bound",
            "该设备已绑定邮箱账号，请使用邮箱登录",
        )
    existing = database.get_device(device_id)
    if existing is not None:
        # Already-registered device: never re-gated, whatever the
        # client sends now.
        device = existing
    elif body.birth_date is None and body.age is None:
        # Anonymous read-only browsing: no age known, no gate here;
        # the 18+ gate applies at email registration. This device
        # cannot send letters / earn points (see _is_registered).
        device = database.get_or_create_device(
            device_id, emergency_contact=body.emergency_contact,
            allow_unknown_age=True,
        )
    else:
        # New device claiming an age: birth_date 18+ or refusal.
        # Age-only raises birth_date_required in the resolver.
        effective_age, birth_date_iso, _source = _resolve_registration_age(
            body.birth_date, body.age,
        )
        try:
            device = database.get_or_create_device(
                device_id, age=effective_age,
                emergency_contact=body.emergency_contact,
                birth_date=birth_date_iso,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    # System-locale region report for postmarks (country +
    # province/state only). Fills only while unset and never
    # overwrites an account-page setting; a malformed report is
    # ignored rather than failing authentication.
    if body.region_country or body.region_state:
        try:
            database.set_device_region(
                device_id, body.region_country, body.region_state,
                source="system")
        except ValueError:
            pass
    # Anonymous browsing earns no points: only email-registered
    # accounts collect login points (see _is_registered).
    if _is_registered(device_id):
        database.award_point(device_id, "login")
    return {
        "token": issue_token(device["device_id"]),
        "device_id": device["device_id"],
        "plan": billing.current_tier(device["device_id"]),
        "minor_mode": bool(device["minor_mode"]),
        "age": device["age"],
        # What the stored row actually carries (a pre-existing device
        # keeps its old state — old accounts are never re-gated).
        "is_adult": device.get("is_adult"),
        "age_source": ("birth_date" if device.get("has_birth_date")
                       else "legacy_age" if device.get("age") is not None
                       else "unknown"),
    }


@app.post("/api/v1/auth/login")
def auth_login(device_id: str = Depends(get_current_device)):
    # Anonymous browsing earns no points (see auth_device).
    awarded = database.award_point(device_id, "login") if _is_registered(device_id) else 0
    return {"device_id": device_id, "points_awarded": awarded, "points": database.points_balance(device_id)}


@app.post("/api/v1/auth/logout")
def auth_logout(device_id: str = Depends(get_current_device)):
    """H1: revoke every token for this device (bump token_version).
    The token used for this very call stops working immediately
    afterwards — the client must re-authenticate (/auth/device for
    anonymous devices, /auth/login-email for email accounts)."""
    database.bump_token_version(device_id)
    return {"ok": True}


# ---------- email accounts (M1) ----------

# H2 brute-force lockout (email login): 5 failures for one IP+account
# lock that pair for 15 minutes; the 6th attempt inside the window
# gets 429 + Retry-After. The lock is checked BEFORE the password is
# verified, so a locked account leaks nothing about the password.
EMAIL_LOCK_MAX_FAILURES = 5
EMAIL_LOCK_SECONDS = 900


def _client_ip(request: Request) -> str:
    if request.client:
        return request.client.host
    return "unknown"


def _require_captcha_or_400(token: str | None, text: str | None) -> None:
    ok, reason = email_auth.check_captcha(token, text)
    if not ok:
        code, detail = {
            "missing": ("captcha_missing", "需要图形验证码"),
            "invalid": ("captcha_invalid", "图形验证码无效或已过期"),
            "expired": ("captcha_expired", "图形验证码已过期"),
            "wrong": ("captcha_wrong", "图形验证码错误"),
        }.get(reason, ("captcha_wrong", "图形验证码错误"))
        raise ApiError(400, code, detail)


def _is_registered(device_id: str) -> bool:
    """True when this device belongs to an email-registered account
    (a row in users) — as opposed to a purely anonymous device.
    Anonymous browsing is read-only: no letters, no points, no
    relationships. Registered-but-unverified accounts count as
    registered (verification only gates password change / recovery)."""
    return database.get_user_by_device(device_id) is not None


def _require_registered(device_id: str) -> None:
    """Gate every side-effecting user API behind registration.

    Anonymous devices are read-only browsing: no sending, reading
    (points), manual reply processing, relationship changes, or
    referrals. Same error code as the send-letter gate.
    """
    if not _is_registered(device_id):
        raise ApiError(
            403, "anonymous_letter_forbidden",
            "发信需要注册邮箱账号，匿名浏览只能看看",
        )


# SECURITY DEBT (review2, 2026-12-21): the bare device_id path below
# is a legacy trust model — a client-supplied UUID is not proof of
# ownership, and /auth/device will issue a token for a submitted id.
# New clients always send device_token. Sunset plan: after the
# closed-test cohort is on token-sending builds (target: first
# production release + 90 days), reject bare-id linking entirely.
def _resolve_link_device(device_id: str | None, device_token: str | None) -> str | None:
    """Anonymous device the client asks to migrate, if any. A
    device_token (anonymous bearer token) proves ownership and wins; a
    bare device_id is accepted too — anonymous ids are unguessable
    client-generated ids and /auth/device already issues a token for
    any claimed id, so this matches the existing trust model. When
    both are sent and disagree, the verified token wins and the bare
    id is ignored: shipped clients can hold a stored device_id that
    drifted from the token's device (first-launch id-generation
    race), and refusing registration over that left users stuck with
    no way to recover. The token is the proof of ownership anyway."""
    if device_token and device_token.strip():
        return verify_token(device_token.strip())
    if device_id and device_id.strip():
        return device_id.strip()
    return None


# Virtual-world name: 1-20 chars, Chinese / letters / digits only.
# No real-name check is ever done; the name is only how pen pals
# address the user.
_DISPLAY_NAME_RE = re.compile(r"^[\u4e00-\u9fffA-Za-z0-9]{1,20}$")


def _validate_display_name(value: object) -> str:
    name = value.strip() if isinstance(value, str) else ""
    if not _DISPLAY_NAME_RE.match(name):
        raise ApiError(
            400, "invalid_display_name",
            "虚拟世界姓名为 1-20 字，仅限中文、字母、数字",
        )
    return name


def _public_profile(device_id: str) -> dict:
    user = database.get_user_by_device(device_id)
    region = database.device_region(device_id)
    return {
        "device_id": device_id,
        "email": user["email"] if user else None,
        "display_name": user["display_name"] if user else None,
        "email_verified": bool(user["email_verified"]) if user else False,
        "plan": billing.current_tier(device_id),
        # Postmark region (country + province/state, never city).
        "region_country": region["region_country"],
        "region_state": region["region_state"],
        "region_source": region["region_source"],
    }


@app.post("/api/v1/auth/register")
def auth_register(body: RegisterIn):
    email = email_auth.normalize_email(body.email)
    if not email_auth.valid_email(email):
        raise ApiError(400, "invalid_email", "邮箱格式不正确")
    if len(body.password) < 8:
        raise ApiError(400, "password_too_short", "密码至少 8 位")
    # H3: birth_date is REQUIRED for new registrations. The legacy
    # age number alone never registers any more — not even 14-17
    # (previously minor_mode) — so the 18+ gate cannot be bypassed
    # by omitting birth_date. Already-registered accounts are never
    # re-gated; /auth/device keeps its existing behaviour.
    if body.birth_date is None:
        raise ApiError(400, "birth_date_required", "请填写出生日期")
    # Birth-date gate first, before the single-use captcha is spent:
    # an under-18 / malformed / future birth date must not burn it.
    effective_age, birth_date_iso, age_source = _resolve_registration_age(
        body.birth_date, body.age,
    )
    _require_captcha_or_400(body.captcha_token, body.captcha_text)
    if database.get_user_by_email(email):
        raise ApiError(400, "email_already_registered", "该邮箱已注册")
    display_name = _validate_display_name(body.display_name)
    linked = _resolve_link_device(body.device_id, body.device_token)
    if linked is not None:
        other = database.get_user_by_device(linked)
        if other is not None:
            raise ApiError(409, "device_already_bound", "该设备已绑定其他邮箱账号")
    # The email account is a fresh "email-" device: the only identity
    # from now on. Anonymous data migrates into it (deduped, idempotent)
    # and the anonymous device is retired — it can no longer produce
    # new data.
    device_id = "email-" + secrets.token_hex(12)
    try:
        device = database.get_or_create_device(
            device_id, age=effective_age, birth_date=birth_date_iso,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    migrated = dict(database.ZERO_MERGE)
    if linked is not None and linked != device_id:
        migrated = database.merge_device_data(linked, device_id, retire_source=True)
    database.create_user(
        email, email_auth.hash_password(body.password),
        effective_age if effective_age is not None else device.get("age"),
        device_id,
        display_name=display_name,
        birth_date=birth_date_iso,
    )
    database.award_point(device_id, "login")
    return {
        "token": issue_token(device_id),
        "device_id": device_id,
        "email": email,
        "email_verified": False,
        "display_name": display_name,
        "plan": billing.current_tier(device_id),
        "minor_mode": bool(device["minor_mode"]),
        "age": device["age"],
        # The birth date itself is never returned — at most the
        # already-adult flag, plus which client path supplied the age.
        "is_adult": device.get("is_adult"),
        "age_source": ("birth_date" if device.get("has_birth_date")
                       else "legacy_age" if device.get("age") is not None
                       else "unknown"),
        "linked_anonymous_device": linked is not None,
        "migrated": migrated,
    }


@app.post("/api/v1/auth/login-email")
def auth_login_email(body: LoginEmailIn, request: Request):
    email = email_auth.normalize_email(body.email)
    ip = _client_ip(request)
    retry_after = database.login_lock_retry_after(
        "email", ip, email, EMAIL_LOCK_MAX_FAILURES, EMAIL_LOCK_SECONDS,
    )
    if retry_after:
        # No password — and no email — is ever logged here, only the
        # IP and the remaining lock time.
        logger.warning(
            "email login locked out: ip=%s retry_after=%ss", ip, retry_after,
        )
        raise ApiError(
            429, "rate_limited", "登录尝试次数过多，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )
    user = database.get_user_by_email(email)
    if not user or not email_auth.verify_password(body.password, user["password_hash"]):
        database.record_login_failure("email", ip, email)
        raise ApiError(401, "invalid_credentials", "邮箱或密码错误")
    database.clear_login_failures("email", ip, email)
    device_id = user["device_id"]
    linked = _resolve_link_device(body.device_id, body.device_token)
    migrated = dict(database.ZERO_MERGE)
    if linked is not None and linked != device_id:
        # One-time migration for accounts registered before the merge
        # existed: fold the anonymous device's data into the email
        # account (deduped, idempotent) and retire the anonymous
        # device. A device already bound to another email is refused.
        other = database.get_user_by_device(linked)
        if other is not None and other["email"] != email:
            raise ApiError(409, "device_already_bound", "该设备已绑定其他邮箱账号")
        migrated = database.merge_device_data(linked, device_id, retire_source=True)
    database.award_point(device_id, "login")
    return {
        "token": issue_token(device_id),
        "device_id": device_id,
        "email": email,
        "email_verified": bool(user["email_verified"]),
        "display_name": user.get("display_name"),
        "plan": billing.current_tier(device_id),
        "migrated": migrated,
    }


@app.get("/api/v1/auth/me")
def auth_me(device_id: str = Depends(get_current_device)):
    """Profile for the 我的 page: email account + virtual-world name.
    Anonymous devices get email/display_name None."""
    return _public_profile(device_id)


@app.patch("/api/v1/auth/display-name")
def auth_update_display_name(body: DisplayNameIn, device_id: str = Depends(get_current_device)):
    """Rename the virtual-world name. Takes effect immediately — the
    next reply generation reads it live from the users row. Email
    accounts only: anonymous devices have no name to rename."""
    user = database.get_user_by_device(device_id)
    if not user:
        raise ApiError(400, "account_email_not_bound", "该账号未绑定邮箱，请先注册邮箱账号")
    name = _validate_display_name(body.display_name)
    database.update_user_display_name(user["email"], name)
    return _public_profile(device_id)


@app.patch("/api/v1/auth/region")
def auth_update_region(body: RegionIn,
                       device_id: str = Depends(get_current_device)):
    """Set the account postmark region (country + province/state,
    never a precise city). A user setting wins over the system
    locale report from then on, including clearing both fields."""
    _require_registered(device_id)
    try:
        database.set_device_region(
            device_id, body.region_country, body.region_state,
            source="user")
    except ValueError as e:
        raise ApiError(400, "invalid_region", str(e)) from e
    return _public_profile(device_id)


@app.get("/api/v1/auth/captcha")
def auth_captcha():
    token, _code, png = email_auth.create_captcha()
    return Response(
        content=png,
        media_type="image/png",
        headers={"X-Captcha-Token": token, "Cache-Control": "no-store"},
    )


def _captcha_required(email: str, ip: str) -> bool:
    """Captcha is required on send-code after 2 failed send-code
    attempts for that email or that IP within an hour."""
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    return (
        database.count_send_failures(email=email, since=since) >= 2
        or database.count_send_failures(ip=ip, since=since) >= 2
    )


def _request_code(email_raw: str, purpose: str, ip: str,
                  captcha_token: str | None, captcha_text: str | None,
                  captcha_gate: bool = True) -> dict:
    """Shared send-code / forgot-password flow. Responses are generic
    and never reveal whether an email is registered."""
    email = email_auth.normalize_email(email_raw)
    if not email_auth.valid_email(email) or purpose not in (
            "verify", "reset", "delete"):
        database.record_send_failure(email, ip)
        raise ApiError(400, "invalid_request", "请求无效")
    if captcha_gate and _captcha_required(email, ip):
        try:
            _require_captcha_or_400(captcha_token, captcha_text)
        except HTTPException:
            database.record_send_failure(email, ip)
            raise
    if not email_auth.smtp_configured():
        raise ApiError(503, "email_not_configured", "email not configured")
    now = datetime.now(timezone.utc)
    # per-email 1/min, 5/hour; per-IP 10/hour
    since_min = (now - timedelta(minutes=1)).isoformat()
    since_hour = (now - timedelta(hours=1)).isoformat()
    retry_after = None
    if database.count_send_events(email=email, since=since_min) >= 1:
        last = database.latest_send_event_at(email, since_min)
        try:
            elapsed = (now - datetime.fromisoformat(last)).total_seconds()
        except (TypeError, ValueError):
            elapsed = 0
        retry_after = max(1, int(60 - elapsed))
    elif database.count_send_events(email=email, since=since_hour) >= 5:
        retry_after = 3600
    elif database.count_send_events(ip=ip, since=since_hour) >= 10:
        retry_after = 3600
    if retry_after is not None:
        database.record_send_failure(email, ip)
        raise ApiError(
            429, "rate_limited", "发送过于频繁，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )
    database.record_send_event(email, ip)
    user = database.get_user_by_email(email)
    if user is not None:
        code = email_auth.create_verification_code(email, purpose)
        try:
            email_auth.send_verification_email(email, code, purpose)
        except email_auth.SmtpNotConfigured as e:
            raise ApiError(503, "email_not_configured", "email not configured") from e
        except Exception as e:
            raise ApiError(503, "email_send_failed", "邮件发送失败，请稍后再试") from e
    return {"ok": True, "message": "验证码已发送"}


@app.post("/api/v1/auth/send-code")
def auth_send_code(body: SendCodeIn, request: Request):
    return _request_code(body.email, body.purpose, _client_ip(request),
                         body.captcha_token, body.captcha_text)


@app.post("/api/v1/auth/verify")
def auth_verify(body: VerifyIn):
    email = email_auth.normalize_email(body.email)
    ok, reason = email_auth.check_code(email, body.code)
    if not ok:
        code, detail = {
            "missing": ("verification_code_invalid", "验证码错误或已过期"),
            "expired": ("verification_code_expired", "验证码已过期，请重新获取"),
            "too_many_attempts": ("verification_code_too_many_attempts", "验证码尝试次数过多，请重新获取"),
            "wrong": ("verification_code_wrong", "验证码错误"),
        }.get(reason, ("verification_code_invalid", "验证码错误或已过期"))
        raise ApiError(400, code, detail)
    email_auth.consume_code(email)
    database.set_user_verified(email)
    return {"ok": True, "email_verified": True}


@app.post("/api/v1/auth/change-password")
def auth_change_password(body: ChangePasswordIn, device_id: str = Depends(get_current_device)):
    user = database.get_user_by_device(device_id)
    if not user:
        raise ApiError(400, "account_email_not_bound", "该账号未绑定邮箱，请先注册邮箱账号")
    if len(body.new_password) < 8:
        raise ApiError(400, "password_too_short", "新密码至少 8 位")
    if body.code:
        ok, reason = email_auth.check_code(user["email"], body.code)
        if not ok:
            raise ApiError(400, "verification_code_invalid", "验证码错误或已过期")
        email_auth.consume_code(user["email"])
    elif not user["email_verified"]:
        raise ApiError(400, "email_not_verified", "邮箱未验证，请使用验证码修改密码")
    elif not body.current_password or not email_auth.verify_password(
        body.current_password, user["password_hash"]
    ):
        raise ApiError(400, "current_password_wrong", "当前密码错误")
    database.update_user_password(user["email"], email_auth.hash_password(body.new_password))
    # H1: the password change revokes every token issued before it.
    database.bump_token_version(device_id)
    return {"ok": True}


@app.post("/api/v1/auth/forgot-password")
def auth_forgot_password(body: ForgotPasswordIn, request: Request):
    # Forgot-password carries no captcha fields; the captcha gate
    # applies to send-code only. Rate limits + generic response still apply.
    return _request_code(body.email, "reset", _client_ip(request), None, None,
                         captcha_gate=False)


@app.post("/api/v1/auth/reset-password")
def auth_reset_password(body: ResetPasswordIn):
    email = email_auth.normalize_email(body.email)
    if len(body.new_password) < 8:
        raise ApiError(400, "password_too_short", "新密码至少 8 位")
    user = database.get_user_by_email(email)
    if user is None:
        raise ApiError(400, "verification_code_invalid", "验证码错误或已过期")
    if not user["email_verified"] and not user["verified_at"]:
        raise ApiError(
            400, "email_not_verified", "该邮箱未验证，无法找回密码"
        )
    ok, reason = email_auth.check_code(email, body.code)
    if not ok:
        raise ApiError(400, "verification_code_invalid", "验证码错误或已过期")
    email_auth.consume_code(email)
    database.invalidate_codes_for_email(email)
    database.update_user_password(email, email_auth.hash_password(body.new_password))
    # H1: the reset revokes every token issued before it.
    database.bump_token_version(user["device_id"])
    return {"ok": True}


# ---------- privacy + account deletion (Play batch B) ----------
#
# Public pages are served by the backend itself (app/public_pages.py),
# reachable at api.slowfriend.app/privacy and /delete-account through
# the existing tunnel — no DNS change. Deletion really hard-deletes
# (app/account_deletion.py); the privacy wording matches that.

@app.get("/api/v1/privacy")
def privacy_json(lang: str = "zh"):
    # lang=en returns the English summary; anything else keeps the
    # Chinese default older clients expect. `lang` is echoed so the
    # app can tell a language-aware server from an older one and fall
    # back to its bundled copy instead of showing the wrong language.
    if lang == "en":
        return {"text": email_auth.PRIVACY_TEXT_EN,
                "updated_at": email_auth.PRIVACY_UPDATED_AT, "lang": "en"}
    return {"text": email_auth.PRIVACY_TEXT,
            "updated_at": email_auth.PRIVACY_UPDATED_AT, "lang": "zh"}


@app.get("/privacy", include_in_schema=False)
def privacy_page():
    return HTMLResponse(content=public_pages.privacy_page_html())


@app.get("/delete-account", include_in_schema=False)
def delete_account_page():
    return HTMLResponse(content=public_pages.delete_account_page_html())


def _require_delete_confirmation(confirm: str) -> None:
    if (confirm or "").strip() != "DELETE":
        raise ApiError(
            400, "deletion_not_confirmed",
            "type DELETE to confirm account deletion",
        )


def _delete_account_or_404(device_id: str, email: str) -> dict:
    try:
        counts = account_deletion.delete_account(device_id, email)
    except LookupError:
        raise ApiError(404, "account_not_found", "account not found")
    except tombstones.DeletionNotCommitted:
        # Independent deletion ledger unreachable: deletion is
        # pending, NOT done — never report success.
        raise ApiError(503, "deletion_pending",
                       "删除暂未完成，请稍后再试")
    except tombstones.TombstoneIsolationFailed:
        # Erase AND isolation failed: fail-closed latch is set,
        # normal traffic is refused until recovery confirms.
        # Do NOT claim the account is isolated.
        logger.exception(
            "account deletion erase+isolation failed; "
            "fail-closed latched, tombstone pending")
        raise ApiError(503, "deletion_pending",
                       "删除暂未完成，请稍后再试")
    except tombstones.TombstoneEraseFailed:
        # Some committed record could not be erased (isolated).
        # If THIS account is in fact gone, deletion completed;
        # otherwise it is pending retry — never fake success.
        if database.get_user_by_device(device_id) is None:
            logger.info("account deleted (prior tombstone "
                        "still pending isolation)")
            return {"ok": True, "deleted": True}
        logger.exception("account deletion erase failed; "
                         "account isolated, tombstone pending")
        raise ApiError(503, "deletion_pending",
                       "删除暂未完成，请稍后再试")
    except Exception:
        # Marker committed but the main-DB erase failed; the
        # target was isolated (tokens revoked — isolation
        # failure raises TombstoneIsolationFailed above) and
        # the committed tombstone settles on retry / startup
        # recovery. Still NOT success.
        logger.exception("account deletion erase failed; "
                         "account isolated, tombstone pending")
        raise ApiError(503, "deletion_pending",
                       "删除暂未完成，请稍后再试")
    # Counts only — never the email or device id — so the log proves
    # a deletion happened without retaining who it was.
    logger.info("account deleted: %s", counts)
    return {"ok": True, "deleted": True}


@app.post("/api/v1/auth/delete-account")
def auth_delete_account(body: DeleteAccountIn, request: Request,
                        device_id: str = Depends(get_current_device)):
    """In-app account deletion (Play requirement): authenticated,
    password re-auth, typed confirmation, then hard delete. The
    token dies with the device row. Password attempts share the
    email-login lockout, so a leaked token cannot be used to
    brute-force the password."""
    _require_delete_confirmation(body.confirm)
    user = database.get_user_by_device(device_id)
    if not user:
        raise ApiError(
            400, "account_email_not_bound",
            "该账号未绑定邮箱，请先注册邮箱账号")
    ip = _client_ip(request)
    retry_after = database.login_lock_retry_after(
        "email", ip, user["email"], EMAIL_LOCK_MAX_FAILURES,
        EMAIL_LOCK_SECONDS,
    )
    if retry_after:
        raise ApiError(
            429, "rate_limited", "尝试次数过多，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )
    if not email_auth.verify_password(body.password, user["password_hash"]):
        database.record_login_failure("email", ip, user["email"])
        raise ApiError(401, "current_password_wrong", "当前密码错误")
    database.clear_login_failures("email", ip, user["email"])
    return _delete_account_or_404(device_id, user["email"])


@app.post("/api/v1/account-deletion/request-code")
def web_delete_request_code(body: ForgotPasswordIn, request: Request):
    """Email a deletion code for the web flow. Generic response and
    the same rate limits as forgot-password (which likewise carries
    no captcha — the page has none to offer); a code is only
    actually sent when the account exists."""
    return _request_code(body.email, "delete", _client_ip(request),
                         None, None, captcha_gate=False)


@app.post("/api/v1/account-deletion")
def web_delete_account(body: WebDeleteAccountIn, request: Request):
    """Web account deletion (Play requirement: usable after
    uninstalling). Identity is proven by the account password or
    by an emailed deletion code (purpose="delete" only — a
    verify/reset code cannot delete). Password attempts share the
    email-login lockout. Failures are generic and delete nothing."""
    _require_delete_confirmation(body.confirm)
    email = email_auth.normalize_email(body.email)
    ip = _client_ip(request)
    if not email_auth.valid_email(email) or not (body.password or body.code):
        raise ApiError(400, "invalid_request", "请求无效")
    user = database.get_user_by_email(email)
    if body.code:
        ok, _reason = email_auth.check_code(email, body.code,
                                            purpose="delete")
        if not ok or user is None:
            raise ApiError(
                401, "verification_code_invalid", "验证码错误或已过期")
        email_auth.consume_code(email, purpose="delete")
    else:
        retry_after = database.login_lock_retry_after(
            "email", ip, email, EMAIL_LOCK_MAX_FAILURES,
            EMAIL_LOCK_SECONDS,
        )
        if retry_after:
            raise ApiError(
                429, "rate_limited", "尝试次数过多，请稍后再试",
                headers={"Retry-After": str(retry_after)},
            )
        if user is None or not email_auth.verify_password(
                body.password or "", user["password_hash"]):
            database.record_login_failure("email", ip, email)
            raise ApiError(401, "invalid_credentials", "邮箱或密码错误")
        database.clear_login_failures("email", ip, email)
    return _delete_account_or_404(user["device_id"], email)


# ---------- characters ----------

@app.get("/api/v1/characters")
def list_characters(region: str | None = None, lang: str | None = None,
                    device_id: str = Depends(get_current_device)):
    """Global roster (21); region only reorders: pinned (weight 2)
    first, secondary (1) next, dossier order otherwise, Ari (AI01)
    always last so its AI identity is unmistakable. Nobody hidden."""
    ctx = _unlock_context(device_id)
    chars = database.list_characters()
    order = {c["id"]: i for i, c in enumerate(CHARACTERS)}
    def sort_key(c):
        weight = 0
        if region:
            weight = (c.get("region_weights") or {}).get(region.upper(), 0)
        return (1 if c["id"] == "AI01" else 0, -weight,
                order.get(c["id"], 999))
    chars.sort(key=sort_key)
    return [_public_character_for(c, ctx, lang=lang) for c in chars]


@app.get("/api/v1/characters/{character_id}")
def get_character(character_id: str, lang: str | None = None,
                  device_id: str = Depends(get_current_device)):
    char = database.get_character(character_id)
    if not char or char.get("listing_status") == "draft":
        raise ApiError(404, "character_not_found", "character not found")
    return _public_character_for(char, _unlock_context(device_id), lang=lang)



# ---------- monthly issues (月度征友启事) ----------

def _issue_public(issue: dict | None, phase: str | None = None):
    if issue is None:
        return None
    return {
        "id": issue["id"],
        "issue_key": issue["issue_key"],
        "title": issue["title"],
        "phase": phase or database.issue_phase(issue),
        "starts_at": issue["starts_at"],
        "ends_at": issue["ends_at"],
        "grace_until": issue["grace_until"],
        "grace_days": issue["grace_days"],
        "is_inaugural": issue["is_inaugural"],
        "character_count": issue["character_count"],
        "character_ids": issue["character_ids"],
    }


def _archive_card(char: dict, ctx: dict, lang: str | None = None) -> dict:
    """Archive 名录卡 for free/member: small avatar + name + city +
    occupation + motto, detail locked. Full detail is premium access
    (or an already-redeemed / communicated pen pal)."""
    full = _public_character_for(char, ctx, lang=lang)
    return {
        "id": full["id"],
        "name": full["name"],
        "name_en": full.get("name_en"),
        "age": full["age"],
        "gender": full["gender"],
        "occupation": full["occupation"],
        "occupation_en": full.get("occupation_en"),
        "city": full["city"],
        "city_en": full.get("city_en"),
        "motto": full["motto"],
        "motto_en": full.get("motto_en"),
        "photo_url": full["photo_url"],
        "photo_status": full["photo_status"],
        "is_ai": full["is_ai"],
        "is_ai_persona": full["is_ai_persona"],
        "ai_label": full["ai_label"],
        "relationship": full["relationship"],
        "unlocked": full["unlocked"],
        "unlock_state": full["unlock_state"],
        "unlock_source": full["unlock_source"],
        "issue_status": full["issue_status"],
        "issue_key": full["issue_key"],
        "is_new_in_issue": full["is_new_in_issue"],
        "is_resident": full["is_resident"],
        "communicated": full["communicated"],
        "can_write": full["can_write"],
        "can_open_now": full["can_open_now"],
        "open_paths": full["open_paths"],
        "detail_locked": True,
    }


@app.get("/api/v1/issues/current")
def current_issue(lang: str | None = None,
                  device_id: str = Depends(get_current_device)):
    """The unified current issue (same roster for everyone) plus the
    previous issue while it is inside its 7-day grace window
    (补寄期). Full character detail: anyone may write a first letter
    to a listed pen pal, subject to the usual slot/daily caps."""
    ctx = _unlock_context(device_id)
    current, grace = database.current_and_grace_issues()
    chars = {c["id"]: c for c in database.list_characters(
        include_draft=True)}

    def roster(issue, exclude=()):
        if issue is None:
            return []
        return [_public_character_for(chars[cid], ctx, lang=lang)
                for cid in issue["character_ids"]
                if cid in chars and cid not in exclude
                and chars[cid].get("listing_status")
                not in ("draft", "retired")]

    current_ids = set(current["character_ids"]) if current else set()
    return {
        "server_time": database.issue_now().isoformat(),
        "timezone": "Asia/Shanghai",
        "plan": ctx["plan"],
        "issue": _issue_public(current, "current"),
        "characters": roster(current),
        "grace_issue": _issue_public(grace, "grace"),
        "grace_characters": roster(grace, exclude=current_ids),
    }


@app.get("/api/v1/issues/archive")
def archive_issues(lang: str | None = None,
                   device_id: str = Depends(get_current_device)):
    """Past issues, newest first. Free/member see 名录卡 (avatar,
    name, city, occupation, motto) with detail locked; premium reads
    the full archive and may write to anyone in it. A pen pal the
    user already redeemed (points/invite/member) or communicated
    with is shown in full on every tier."""
    ctx = _unlock_context(device_id)
    chars = {c["id"]: c for c in database.list_characters(
        include_draft=True)}
    issues = []
    for issue in database.archive_issues():
        entries = []
        for cid in issue["character_ids"]:
            char = chars.get(cid)
            if char is None or char.get("listing_status") == "draft":
                continue
            full = _public_character_for(char, ctx, lang=lang)
            if (ctx["plan"] == "premium" or full["communicated"]
                    or full["unlocked"]):
                entries.append({**full, "detail_locked": False})
            else:
                entries.append(_archive_card(char, ctx, lang=lang))
        issues.append({
            **_issue_public(issue, issue["phase"]),
            "characters": entries,
        })
    return {
        "server_time": database.issue_now().isoformat(),
        "timezone": "Asia/Shanghai",
        "plan": ctx["plan"],
        "access": "full" if ctx["plan"] == "premium" else "cards",
        "issues": issues,
    }

# ---------- letters ----------

@app.post("/api/v1/letters", status_code=status.HTTP_201_CREATED)
def send_letter(body: LetterIn, device_id: str = Depends(get_current_device)):
    # Sensitive-phrase gate runs BEFORE every business-rule
    # rejection: if this letter is refused (anonymous, unanswered
    # letter, daily caps, locked character), the error
    # response still carries crisis_resources so help information
    # reaches the user. The dual-model intent adjudication runs
    # only after all business rules pass (below), so a refused
    # letter's text is never sent to the judges.
    keyword_hit = crisis.detect_crisis(body.text)
    is_crisis = keyword_hit
    # Hotlines follow the user's device-reported region, not the
    # deployment region: an overseas user must not get CN numbers.
    # Unknown/unset region falls back inside crisis_resources.
    user_region = (database.device_region(device_id)["region_country"]
                   if is_crisis else None)
    crisis_extra = (
        {"crisis_resources": crisis.crisis_resources(
            region=user_region,
            language=detect_language(body.text))} if is_crisis else None
    )
    # Sending needs an email-registered account: anonymous browsing is
    # read-only. Registered-but-unverified accounts CAN send (only
    # password change / recovery require verification).
    if not _is_registered(device_id):
        raise ApiError(
            403, "anonymous_letter_forbidden",
            "发信需要注册邮箱账号，匿名浏览只能看看",
            extra=crisis_extra,
        )
    ok, problems = validate_user_letter(body.text)
    if not ok:
        detail = "; ".join(problems)
        if any(p == "letter is empty" for p in problems):
            code = "letter_empty"
        elif any("must be at most" in p for p in problems):
            code = "letter_too_long"
        else:
            code = "invalid_letter"
        raise ApiError(400, code, detail, extra=crisis_extra)
    character_id = body.character_id.strip()
    char = database.get_character(character_id)
    if not char or char.get("listing_status") == "draft":
        raise ApiError(404, "character_not_found", "character not found", extra=crisis_extra)
    device, tier = _device_plan(device_id)
    # Server-enforced monthly-issue write gate (never client-only),
    # shared with the legacy switch endpoint.
    _require_write_eligible(
        device_id, char, device["plan"], extra=crisis_extra)

    # Fast-path daily-cap check. This is NOT the enforcement —
    # concurrent requests can all pass them — they exist so an
    # ordinary refusal happens before crisis adjudication (a refused
    # letter's text is never sent to the judges) and with the exact
    # error precedence below. The authoritative check is
    # create_user_letter_atomically further down, which re-checks
    # every rule and inserts in one BEGIN IMMEDIATE transaction
    # (prelaunch A2); a race loser is rejected there with the same
    # codes.
    # Same pen pal: at most 1 letter/day on every tier.
    if database.count_today_sends_to(device_id, character_id) >= 1:
        raise ApiError(
            429, "character_daily_limit",
            "at most 1 letter per day to the same pen pal",
            extra=crisis_extra)
    # Daily send cap per account across recipients.
    if database.count_today_sends(device_id) >= tier["daily_send_cap"]:
        raise ApiError(
            429, "daily_send_limit",
            f"daily send limit reached ({tier['daily_send_cap']} letter(s) per day for the {device['plan']} plan)",
            extra=crisis_extra,
        )
    # Relationship must not be past its ended reconnect window
    # (active pen pals are unlimited; atomic send starts/resumes it).
    rel = database.get_relationship(device_id, character_id)
    if not rel or rel["status"] != "active":
        if (rel and rel["status"] == "ended"
                and (not rel.get("reconnect_until")
                     or rel["reconnect_until"] < date.today().isoformat())):
            raise ApiError(
                410, "relationship_expired",
                "reconnect window (30 days) has passed; "
                "this relationship is closed to the user",
                extra=crisis_extra,
            )

    # Dual-model crisis-intent adjudication: a sensitive-phrase hit
    # is judged in parallel by two judges on different providers /
    # models in ONE parallel round; only both-harmless clears it
    # (one-veto, no reason-exchange round). Any failure is crisis
    # (fail-closed template below). This runs OUTSIDE the send
    # transaction — holding the SQLite write lock across judge
    # calls would serialise every send behind them.
    intent_result = None
    if keyword_hit:
        intent_result = crisis_intent.assess(body.text.strip())
        is_crisis = intent_result.crisis
    # Crisis protocol: explicit self-harm / suicidal expression gets
    # the fixed template reply SYNCHRONOUSLY below (no waiting for
    # the hourly scheduler), and the resources are also returned in
    # THIS response. The aggregate counter is recorded once, inside
    # deliver_crisis_reply's atomic claim.
    now_utc = datetime.now(timezone.utc)
    account_first = database.count_account_user_letters(device_id) == 0
    due_first = now_utc if is_crisis else reply_due_at(
        now_utc, device["plan"], True)
    due_repeat = now_utc if is_crisis else reply_due_at(
        now_utc, device["plan"], False)
    due_first_today = now_utc if is_crisis else reply_due_at(
        now_utc, device["plan"], False, is_first_today=True)
    try:
        letter, is_first = database.create_user_letter_atomically(
            device_id, character_id, body.text.strip(),
            reply_due_at_first=due_first.isoformat(),
            reply_due_at_repeat=due_repeat.isoformat(),
            daily_send_cap=tier["daily_send_cap"],
            reply_due_at_first_today=due_first_today.isoformat(),
        )
    except database.LetterSendRejected as e:
        status_by_code = {
            "daily_send_limit": 429,
            "character_daily_limit": 429,
            "relationship_expired": 410,
        }
        detail = str(e)
        if e.code == "daily_send_limit":
            detail = (
                f"daily send limit reached ({tier['daily_send_cap']} "
                f"letter(s) per day for the {device['plan']} plan)")
        raise ApiError(
            status_by_code.get(e.code, 409), e.code, detail,
            extra=crisis_extra) from e
    if intent_result is not None:
        try:
            crisis_intent.record_verdict(letter["id"], intent_result)
        except Exception:
            logger.exception("crisis intent verdict persist failed")
    # Written to = open forever (never re-locks when a subscription
    # ends). Record the grant explicitly as well as deriving it from
    # letter history, so the source is auditable.
    if device["plan"] in ("member", "premium"):
        database.grant_unlock(device_id, character_id,
                              f"{device['plan']}_communication")
    database.award_point(device_id, "write", ref_id=str(letter["id"]))
    database.mark_referral_successful(device_id)
    if not is_crisis:
        # In-transit letters must not advance relationship state:
        # interaction count / stage / familiarity / traits advance
        # only when the reply is committed (replies.py), so this
        # letter cannot influence its own reply context. Only the
        # cadence snapshot (tone for THIS reply, from the silence
        # gap at arrival) is computed now, without writing persona.
        # Crisis letters never advance evolution either.
        snap = evolution.preview_cadence(device_id, character_id)
        database.set_letter_cadence_snapshot(
            letter["id"], snap.get("cadence_state") or "active",
            snap.get("cadence_gap_days"))
    if account_first and not is_crisis:
        # First reply is due within ~1 minute: pull the scheduler
        # pass forward to just after the due moment.
        from . import scheduler as _scheduler
        _scheduler.wake_scheduler(
            delay_seconds=max(
                0.0, (due_first - datetime.now(timezone.utc))
                .total_seconds()))
    if is_crisis:
        # Synchronous template reply: the user sees hotlines in the
        # thread immediately, not up to an hour later when the
        # scheduler next runs. process_due_replies remains as the
        # fallback for letters queued before this shipped, and the
        # atomic claim prevents any double reply / double count.
        deliver_crisis_reply(device_id, letter, char["name"])
        letter = database.get_letter(device_id, letter["id"]) or letter
    result = _public_letter(letter, device["plan"])
    if is_crisis:
        result["crisis_resources"] = crisis.crisis_resources(
            region=user_region,
            language=detect_language(body.text))
    return result


def _thread_visible(device_id: str, character_id: str) -> None:
    """A thread is user-visible while the relationship is active or
    inside its 30-day reconnect window. Past the window the user sees
    nothing (410) — the encrypted server data is retained for
    legal/audit only."""
    rel = database.get_relationship(device_id, character_id)
    if rel and rel["status"] == "ended":
        if not rel.get("reconnect_until") or rel["reconnect_until"] < date.today().isoformat():
            raise ApiError(
                410, "relationship_expired",
                "this relationship ended more than 30 days ago and is no longer visible to you",
            )


@app.get("/api/v1/letters/unread-count")
def unread_count(device_id: str = Depends(get_current_device)):
    """Unread AI replies: delivered and never opened (user_read_at is
    empty; legacy read_at counts as read too)."""
    return {"unread_count": database.count_unread_replies(device_id)}


@app.get("/api/v1/letters")
def list_letters(character_id: str | None = None, device_id: str = Depends(get_current_device)):
    _device, _tier = _device_plan(device_id)
    plan = _device["plan"] if _device else "free"
    if character_id:
        if not database.get_character(character_id):
            raise ApiError(404, "character_not_found", "character not found")
        _thread_visible(device_id, character_id)
        return [_public_letter(l, plan) for l in database.list_thread(device_id, character_id)]
    return [_public_letter(l, plan) for l in database.list_all_letters(device_id)]


@app.get("/api/v1/letters/{letter_id}")
def get_letter(letter_id: int, device_id: str = Depends(get_current_device)):
    letter = database.get_letter(device_id, letter_id)
    if not letter:
        raise ApiError(404, "letter_not_found", "letter not found")
    _thread_visible(device_id, letter["character_id"])
    _device, _tier = _device_plan(device_id)
    plan = _device["plan"] if _device else "free"
    return _public_letter(letter, plan)


@app.post("/api/v1/letters/{letter_id}/read")
def read_letter(letter_id: int, device_id: str = Depends(get_current_device)):
    _require_registered(device_id)
    letter = database.get_letter(device_id, letter_id)
    if not letter:
        raise ApiError(404, "letter_not_found", "letter not found")
    if letter["direction"] != "ai":
        raise ApiError(400, "not_ai_reply", "only AI replies can be marked read")
    # Unread = neither the new user_read_at nor the legacy read_at set.
    # First call records user_read_at and awards +1 (once per letter,
    # enforced by award_point's ref dedupe); repeats never overwrite.
    # Anonymous browsing earns no points (see _is_registered).
    was_unread = not letter.get("user_read_at") and not letter.get("read_at")
    letter = database.mark_letter_read(device_id, letter_id)
    awarded = 0
    if was_unread and _is_registered(device_id):
        awarded = database.award_point(device_id, "read", ref_id=str(letter_id))
    _device, _tier = _device_plan(device_id)
    plan = _device["plan"] if _device else "free"
    return {**_public_letter(letter, plan), "points_awarded": awarded}


# Manual process-due cooldown (prelaunch B): the App never calls
# this endpoint — the scheduler does the real work — so a manual
# trigger is a generation-cost lever an account could hammer
# (each call can burn generation + review calls, and a failing
# letter would be retried at caller speed). One manual pass per
# account per cooldown window; the scheduler path
# (process_all_due_replies) is deliberately NOT limited by this.
# In-memory is enough: single container, and a restart resetting
# the window grants at most one extra manual pass per account.
# Env override exists for tests/ops (0 disables); production
# default is 60s.
PROCESS_DUE_COOLDOWN_DEFAULT_SECONDS = 60
_process_due_last: dict[str, float] = {}
_process_due_lock = threading.Lock()


def _process_due_cooldown_seconds() -> float:
    try:
        value = float(os.environ.get(
            "PENPAL_PROCESS_DUE_COOLDOWN_SECONDS",
            str(PROCESS_DUE_COOLDOWN_DEFAULT_SECONDS)))
    except ValueError:
        return float(PROCESS_DUE_COOLDOWN_DEFAULT_SECONDS)
    return max(0.0, value)


def _claim_process_due_slot(device_id: str) -> int:
    """Claim this account's manual process-due slot.

    Returns 0 when the call may proceed, else the Retry-After
    seconds. The slot is claimed BEFORE processing so concurrent
    calls cannot both generate; a failed pass still consumes the
    slot (the scheduler retries on its own cadence)."""
    cooldown = _process_due_cooldown_seconds()
    if cooldown <= 0:
        return 0
    now = time.monotonic()
    with _process_due_lock:
        # Prune expired entries so the dict cannot grow unbounded
        # with one entry per account that ever called.
        expired = [d for d, ts in _process_due_last.items()
                   if now - ts >= cooldown]
        for d in expired:
            del _process_due_last[d]
        last = _process_due_last.get(device_id)
        if last is not None and now - last < cooldown:
            return max(1, math.ceil(cooldown - (now - last)))
        _process_due_last[device_id] = now
        return 0


@app.post("/api/v1/letters/{letter_id}/expedite")
def expedite_letter(letter_id: int,
                    device_id: str = Depends(get_current_device)):
    """Expedite one in-transit letter's reply to due-now.
    Member 1/month, premium 2/month, free none. Crisis replies are
    already immediate and never consume quota; already-due or
    already-expedited letters are refused without consuming."""
    _require_registered(device_id)
    _device, _tier = _device_plan(device_id)
    # Historical in-transit letters may have no crisis verdict and
    # a future due time (predate the due=now crisis path).
    # Adjudicate fail-closed BEFORE quota is touched: assess_letter
    # persists the verdict, so database.expedite_letter's in-txn
    # keyword guard passes only a proven-harmless letter. A crisis
    # letter is pulled due-now for the template path and refused
    # without consuming quota.
    _letter = database.get_letter(device_id, letter_id)
    if (_letter and _letter.get("direction") == "user"
            and _letter.get("status") == "in_transit"
            and crisis.crisis_class(_letter.get("text") or "") != "none"
            and crisis_intent.assess_letter(_letter)):
        database.mark_letter_due_now(device_id, letter_id)
        from . import scheduler as _scheduler
        _scheduler.wake_scheduler(delay_seconds=0)
        raise ApiError(
            409, "crisis_letter_not_expeditable",
            "crisis replies are already immediate")
    try:
        result = database.expedite_letter(
            device_id, letter_id, _device["plan"])
    except database.ExpediteRejected as e:
        status = 404 if e.code == "letter_not_found" else 409
        if e.code == "expedite_quota_exceeded":
            status = 429
        raise ApiError(status, e.code, str(e)) from e
    from . import scheduler as _scheduler
    _scheduler.wake_scheduler(delay_seconds=0)
    letter = database.get_letter(device_id, letter_id)
    return {**result, "letter": _public_letter(letter, _device["plan"])
            if letter else None}


@app.post("/api/v1/letters/process-due")
def process_due(body: ProcessDueIn | None = None, device_id: str = Depends(get_current_device)):
    # User-device endpoint (not admin): anonymous read-only devices
    # have no letters to process and must not trigger generation.
    _require_registered(device_id)
    # Slow-letter gate: a client-supplied date must never pull a
    # reply earlier than its real due moment. The bound is clamped
    # to now; only letters actually due are generated.
    if body and body.date:
        try:
            date.fromisoformat(body.date)
        except ValueError as e:
            raise ApiError(400, "invalid_date", "date must be YYYY-MM-DD") from e
    retry_after = _claim_process_due_slot(device_id)
    if retry_after:
        raise ApiError(
            429, "rate_limited", "触发过于频繁，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )
    return process_due_replies(device_id, datetime.now(timezone.utc).isoformat())


# ---------- memory management (user's own memories only) ----------
#
# Ari promises users they can view / edit / stop memories; these
# endpoints are that promise. Every operation is scoped to the
# authenticated device: another device's memory id answers 404,
# exactly like a nonexistent one.

def _public_memory(m: dict) -> dict:
    # Additive Batch 2 fields (entity/fact_key/confidence/status/
    # validity/anchor/revision) — old clients ignore them.
    return {
        "id": m["id"],
        "character_id": m["character_id"],
        "kind": m["kind"],
        "text": m["text"],
        "importance": m["importance"],
        "emotion": m.get("emotion"),
        "recall_count": m.get("recall_count", 0),
        "faded": bool(m.get("faded")),
        "disabled": bool(m.get("disabled")),
        "created_at": m.get("created_at"),
        "updated_at": m.get("updated_at"),
        "entity": m.get("entity") or "user",
        "fact_key": m.get("fact_key") or "other",
        "subject_id": m.get("subject_id"),
        "confidence": m.get("confidence") or "medium",
        "status": m.get("status") or "active",
        "anchor": bool(m.get("anchor")),
        "valid_from": m.get("valid_from"),
        "valid_to": m.get("valid_to"),
        "valid_until": m.get("valid_until"),
        "current_revision_id": m.get("current_revision_id"),
        "revision_no": m.get("revision_no"),
    }


@app.get("/api/v1/memories")
def list_memories(character_id: str, limit: int = 300,
                  device_id: str = Depends(get_current_device)):
    """All of this device's memories for one character (including
    faded and user-disabled, flagged), plus the stop-all switch."""
    if not database.get_character(character_id):
        raise ApiError(404, "character_not_found", "character not found")
    memories = database.list_memories(
        device_id, character_id, include_faded=True,
        include_disabled=True, include_inactive=True,
        limit=max(1, min(300, limit)))
    return {
        "character_id": character_id,
        "disabled_all": database.memory_disabled_all(device_id, character_id),
        "embedding_enabled": database.memory_embedding_enabled(
            device_id, character_id),
        "memories": [_public_memory(m) for m in memories],
    }


@app.patch("/api/v1/memories/{memory_id}")
def patch_memory(memory_id: int, body: MemoryPatchIn,
                 device_id: str = Depends(get_current_device)):
    fields: dict = {}
    if body.text is not None:
        text = body.text.strip()
        if not text:
            raise ApiError(400, "memory_text_empty", "memory text is empty")
        # Edited memories re-enter LLM context: keep the same guards
        # as distilled ones (no crisis content, no banned framing).
        if crisis.contains_crisis_content(text) or contains_banned(text):
            raise ApiError(400, "memory_text_rejected",
                           "memory text contains content that cannot be stored")
        fields["text"] = text
    if body.kind is not None:
        if body.kind not in database.MEMORY_KINDS:
            raise ApiError(400, "memory_kind_invalid", "unknown memory kind")
        fields["kind"] = body.kind
    if body.importance is not None:
        fields["importance"] = body.importance
    if body.disabled is not None:
        fields["disabled"] = 1 if body.disabled else 0
    updated = database.update_memory_for_device(device_id, memory_id, fields)
    if updated is None:
        raise ApiError(404, "memory_not_found", "memory not found")
    return _public_memory(updated)


@app.delete("/api/v1/memories/{memory_id}")
def delete_memory(memory_id: int,
                  device_id: str = Depends(get_current_device)):
    # Tombstone protocol (定稿 §2.5): success only after the
    # independent fault domain commits the deletion. When it
    # cannot confirm, the memory is isolated (disabled) and the
    # API says so — never a false "deleted".
    try:
        deleted = database.delete_memory_for_device(
            device_id, memory_id)
    except (tombstones.DeletionNotCommitted,
            tombstones.TombstoneIsolationFailed,
            tombstones.TombstoneEraseFailed):
        raise ApiError(
            503, "deletion_pending",
            "deletion could not be confirmed yet; the memory has "
            "been disabled and deletion will complete on recovery")
    if not deleted:
        raise ApiError(404, "memory_not_found", "memory not found")
    return {"deleted": True, "id": memory_id}


@app.delete("/api/v1/letters/{letter_id}")
def delete_letter(letter_id: int,
                  device_id: str = Depends(get_current_device)):
    _require_registered(device_id)
    # Same tombstone protocol as memory deletion, then evidence
    # re-evaluation of memories distilled from this letter
    # (定稿 §2.1b) in one transaction.
    try:
        deleted = database.delete_letter_for_device(
            device_id, letter_id)
    except (tombstones.DeletionNotCommitted,
            tombstones.TombstoneIsolationFailed,
            tombstones.TombstoneEraseFailed):
        raise ApiError(
            503, "deletion_pending",
            "deletion could not be confirmed yet and will "
            "complete on recovery")
    if not deleted:
        raise ApiError(404, "letter_not_found", "letter not found")
    return {"deleted": True, "id": letter_id}


@app.put("/api/v1/memories/settings")
def put_memory_settings(body: MemorySettingsIn,
                        device_id: str = Depends(get_current_device)):
    """Stop (or resume) all memory use for one character: while
    stopped, nothing is injected into reply context and no new
    memories are distilled."""
    character_id = body.character_id.strip()
    if not database.get_character(character_id):
        raise ApiError(404, "character_not_found", "character not found")
    if body.disabled_all is not None:
        database.set_memory_disabled_all(
            device_id, character_id, body.disabled_all)
    if body.embedding_enabled is not None:
        database.set_memory_embedding_enabled(
            device_id, character_id, body.embedding_enabled,
            keep_existing=body.keep_existing_embeddings)
    return {
        "character_id": character_id,
        "disabled_all": database.memory_disabled_all(
            device_id, character_id),
        "embedding_enabled": database.memory_embedding_enabled(
            device_id, character_id),
    }


# ---------- relationships ----------

@app.get("/api/v1/relationships")
def list_relationships(device_id: str = Depends(get_current_device)):
    return database.list_relationships(device_id)


@app.post("/api/v1/relationships/{character_id}/end")
def end_relationship(character_id: str, device_id: str = Depends(get_current_device)):
    _require_registered(device_id)
    rel = database.end_relationship(device_id, character_id)
    if not rel:
        raise ApiError(404, "relationship_not_found", "relationship not found")
    return {
        **rel,
        "note": "30 天内可以再次联系到原来的人物；超过 30 天后 App 里不再显示这段关系，"
                "服务端加密留存至删除账号，用户侧不可恢复。",
    }


@app.post("/api/v1/relationships/{character_id}/reconnect")
def reconnect_relationship(character_id: str, device_id: str = Depends(get_current_device)):
    _require_registered(device_id)
    device, tier = _device_plan(device_id)
    try:
        rel = database.reconnect_relationship(device_id, character_id)
    except ValueError as e:
        # Past the 30-day window: user-side gone (410).
        if "30 days" in str(e):
            raise ApiError(410, "relationship_expired", str(e)) from e
        raise ApiError(409, "relationship_not_found", str(e)) from e
    return rel


@app.post("/api/v1/relationships/{character_id}/switch")
def switch_relationship(character_id: str,
                        device_id: str = Depends(get_current_device)):
    """Legacy compatibility: activate this pen pal WITHOUT pausing
    anyone (active pen pals are unlimited on every tier; the app no
    longer has a switch button). Same write-eligibility gate as
    sending; daily cap and reply cadence are per account."""
    _require_registered(device_id)
    char = database.get_character(character_id)
    if not char or char.get("listing_status") == "draft":
        raise ApiError(404, "character_not_found", "character not found")
    device, tier = _device_plan(device_id)
    _require_write_eligible(device_id, char, device["plan"])
    try:
        result = database.switch_relationship(device_id, character_id)
    except ValueError as e:
        if "30 days" in str(e):
            raise ApiError(410, "relationship_expired", str(e)) from e
        raise ApiError(409, "relationship_not_found", str(e)) from e
    return {
        **result["active"],
        "paused_character_ids": result["paused_character_ids"],
        "note": "同时交往人数不限；每天发信上限按账号计算"
                "（不分收件人），回信节奏不变。",
    }


# ---------- points / unlocks / referrals ----------

@app.get("/api/v1/points")
def get_points(device_id: str = Depends(get_current_device)):
    return {
        "points": database.points_balance(device_id),
        "events": database.list_point_events(device_id),
    }


@app.get("/api/v1/unlocks")
def get_unlocks(device_id: str = Depends(get_current_device)):
    ctx = _unlock_context(device_id)
    tier = ctx["tier"]
    return {
        "points": ctx["points"],
        "referral_count": ctx["referral_count"],
        "points_unlocks": database.points_unlocks(
            ctx["points"], len(database.points_unlock_queue())),
        "referral_unlocks": database.referral_unlocks(ctx["referral_count"]),
        "entitled_character_ids": ctx["entitled"],
        "unlocked_character_ids": sorted(ctx["unlocked"]),
        "communicated_character_ids": sorted(ctx["communicated"]),
        "thresholds": {
            "points": [database.points_unlock_threshold(i) for i in
                       range(len(database.points_unlock_queue()))],
            "referrals": [1, 10, 30, 40, 50],
        },
        # max_active_characters is null = unlimited (legacy field).
        "plan": ctx["plan"],
        "can_choose_open": tier["can_choose_open"],
        "all_characters_open": tier["all_characters_open"],
        "max_active_characters": tier["max_active_characters"],
        "daily_send_cap": tier["daily_send_cap"],
        "archive_tickets": ctx["entitlement"]["archive_tickets"],
        "archive_ticket_cap": database.ARCHIVE_TICKET_CAP,
        "expedite_per_month": tier["expedite_per_month"],
        "expedite_used": ctx["entitlement"]["expedite_used"],
        "expedite_remaining": max(
            0, tier["expedite_per_month"]
            - ctx["entitlement"]["expedite_used"]),
    }


@app.post("/api/v1/unlocks/{character_id}/open")
def open_character(character_id: str,
                   device_id: str = Depends(get_current_device)):
    """Redeem a past-issue pen pal. Member spends 1 archive ticket
    (accrues 1/30 days, hold max 2) for a PERMANENT redeem; premium
    archive is unlimited. Free paths: points/referrals. Current/grace
    listing already grants writing and consumes no ticket."""
    _require_registered(device_id)
    char = database.get_character(character_id)
    if not char or char.get("listing_status") == "draft":
        raise ApiError(404, "character_not_found", "character not found")
    plan = billing.current_tier(device_id)
    # Materialise points/referral entitlement first (same grant-on-
    # read as the character list), then: an already-open pen pal
    # (default / points / referral / communicated / premium all-
    # open / earlier choice while subscribed) is returned as-is —
    # no member_choice/premium_choice row is written and no quota
    # is consumed (review round 2). Writing a choice row for e.g.
    # a default or communicated pen pal would burn member quota
    # and could re-lock them after expiry.
    database.evaluate_unlocks(device_id, grant=True)
    # Unpublished gate before the already-open early return:
    # premium all-open must not turn /open into a 200 for a pen
    # pal who has never been published (review P1). An explicit
    # right (default seat / stored ticket / established contact)
    # is already open and returns as-is below.
    issue = database.issue_status_by_character().get(character_id) or {}
    if issue.get("issue_status", "unpublished") == "unpublished" and not (
            char.get("unlocked_by_default")
            or character_id in database.unlock_sources(device_id)
            or character_id in database.communicated_character_ids(
                device_id)):
        raise ApiError(
            403, "character_not_in_current_issue",
            "this pen pal has not been published in an issue yet")
    if character_id in database.unlocked_character_ids(device_id, plan):
        return _public_character_for(char, _unlock_context(device_id))
    if (issue.get("issue_status") in ("current", "grace")
            and char.get("listing_status") not in ("draft", "retired")):
        # Already writable via this issue's listing: return as-is,
        # no member/premium choice ticket, no quota consumed (P2).
        return _public_character_for(char, _unlock_context(device_id))
    if char.get("listing_status") == "retired":
        # Retired: existing contact/ticket returned above; no NEW
        # member/premium choice ticket may reopen them (P1).
        raise ApiError(
            403, "character_retired",
            "this pen pal has retired and cannot be newly opened")
    if plan not in ("member", "premium"):
        raise ApiError(
            403, "member_required_for_early_open",
            "early opening a pen pal by choice needs a membership; "
            "points and referrals also open pen pals")
    if plan == "member":
        remaining = database.spend_archive_ticket(
            device_id, character_id)
        if remaining is None:
            raise ApiError(
                403, "member_choice_quota_exceeded",
                "no archive ticket available (1 per 30 days, hold "
                "at most 2); points and referrals also redeem")
    else:
        # Premium normally has the whole roster open, so this is
        # only reachable for a theoretically still-locked pen pal.
        database.grant_unlock(device_id, character_id, "premium_choice")
    return _public_character_for(char, _unlock_context(device_id))


class InviteRedeemIn(BaseModel):
    code: str = Field(..., min_length=1, max_length=32)


@app.get("/api/v1/invite")
def get_invite(device_id: str = Depends(get_current_device)):
    """My shareable invite code + link and referral progress.
    Invites grant archive-unlock milestones (1/10/30/40/50
    successful referrals -> 1..5 unlocks), not points."""
    _require_registered(device_id)
    code = database.get_or_create_invite_code(device_id)
    count = database.referral_count(device_id)
    return {
        "code": code,
        "link": f"https://slowfriend.app/invite?code={code}",
        "referral_count": count,
        "referral_unlocks": database.referral_unlocks(count),
        "milestones": [m[0] for m in database.REFERRAL_MILESTONES],
    }


@app.post("/api/v1/invite/rotate")
def rotate_invite(device_id: str = Depends(get_current_device)):
    _require_registered(device_id)
    code = database.rotate_invite_code(device_id)
    return {"code": code,
            "link": f"https://slowfriend.app/invite?code={code}"}


@app.post("/api/v1/invite/redeem", status_code=status.HTTP_201_CREATED)
def redeem_invite(body: InviteRedeemIn,
                  device_id: str = Depends(get_current_device)):
    """Redeem an invite code as the referred (new) account, before
    writing the first letter. Success flips when that first letter
    is sent (existing referral flow)."""
    _require_registered(device_id)
    try:
        return database.redeem_invite_code(body.code, device_id)
    except database.ReferralRejected as e:
        status_by_code = {
            "self_referral": 400,
            "invite_code_not_found": 404,
            "referral_device_not_found": 404,
            "referral_already_recorded": 409,
            "referral_not_eligible": 409,
            "referral_daily_limit": 429,
        }
        raise ApiError(
            status_by_code.get(e.code, 400), e.code, str(e)) from e


@app.post("/api/v1/referrals", status_code=status.HTTP_201_CREATED)
def record_referral(body: ReferralIn, device_id: str = Depends(get_current_device)):
    """Register a referral. Anti-self-brush (prelaunch A2, enforced
    in database.record_referral): the referred device must exist,
    must not already be bound to an inviter, must not have written
    a letter yet, and each inviter is capped per day. The response
    never echoes inviter_device_id."""
    _require_registered(device_id)
    try:
        return database.record_referral(device_id, body.referred_device_id.strip())
    except database.ReferralRejected as e:
        status_by_code = {
            "self_referral": 400,
            "referral_device_not_found": 404,
            "referral_already_recorded": 409,
            "referral_not_eligible": 409,
            "referral_daily_limit": 429,
        }
        raise ApiError(
            status_by_code.get(e.code, 400), e.code, str(e)) from e


# ---------- LLM providers ----------

@app.get("/api/v1/llm/providers")
def list_providers(device_id: str = Depends(get_current_device)):
    return list_llm_providers()


# ---------- activities / messages (fetch-on-open) ----------

@app.get("/api/v1/activities")
def list_activities(device_id: str = Depends(get_current_device)):
    return [
        {
            "id": a["id"], "title": a["title"], "body": a["body"],
            "image_url": a["image_url"], "start_at": a["start_at"],
            "end_at": a["end_at"], "active": bool(a["active"]),
        }
        for a in database.list_activities()
    ]


@app.get("/api/v1/messages")
def list_messages(device_id: str = Depends(get_current_device)):
    return [
        {"id": m["id"], "title": m["title"], "body": m["body"], "created_at": m["created_at"]}
        for m in database.list_messages()
    ]


# ---------- membership (store-verified subscription state) ----------

@app.get("/api/v1/membership/status")
def membership_status(device_id: str = Depends(get_current_device)):
    """Current entitlement + tier limits. Prices are shown by the
    store billing UI (Play / App Store) and are never served here;
    see GET /api/v1/billing/entitlement for the same state."""
    _device, tier = _device_plan(device_id)
    ent = billing.entitlement(device_id)
    return {
        "plan": ent["tier"],
        "tier": ent["tier"],
        "entitled": ent["entitled"],
        "subscription_status": ent["status"],
        "product_id": ent["product_id"],
        "platform": ent["platform"],
        "expires_at": ent["expires_at"],
        "auto_renew": ent["auto_renew"],
        "max_active_characters": tier["max_active_characters"],
        "daily_send_cap": tier["daily_send_cap"],
        "reply_interval_days": tier["reply_interval_days"],
        # max_active_characters null = unlimited active pen pals.
        "can_choose_open": tier["can_choose_open"],
        "member_choice_remaining": database.entitlement_state(
            device_id, ent["tier"])["archive_tickets"],
        "archive_tickets": database.entitlement_state(
            device_id, ent["tier"])["archive_tickets"],
        "archive_ticket_cap": database.ARCHIVE_TICKET_CAP,
        "expedite_per_month": tier["expedite_per_month"],
        "expedite_used": database.entitlement_state(
            device_id, ent["tier"])["expedite_used"],
        "expedite_remaining": max(
            0, tier["expedite_per_month"] - database.entitlement_state(
                device_id, ent["tier"])["expedite_used"]),
        "all_characters_open": tier["all_characters_open"],
    }
