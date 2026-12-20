"""Store billing: Google Play + App Store subscription verification.

Entitlement is driven ONLY by rows in the subscriptions table, and
rows are written ONLY after verification against the store:

- POST /api/v1/billing/google/verify — Play Developer API
  subscriptionsv2.get (+ acknowledge when pending).
- POST /api/v1/billing/google/rtdn — Real-time Developer
  Notifications via Pub/Sub push. The notification is a hint; when
  Google credentials are configured the authoritative state is
  re-fetched from the Play Developer API before applying.
- POST /api/v1/billing/apple/verify — App Store Server API
  (Get Transaction Info + Get All Subscription Statuses), or a
  client-supplied signedTransactionInfo JWS verified against the
  Apple root CA.
- POST /api/v1/billing/apple/notifications — App Store Server
  Notifications V2; the signedPayload JWS chain is verified against
  the configured Apple root CA. No root configured = 503, never
  accept unverified.
- GET  /api/v1/billing/entitlement — current tier / expiry /
  auto-renew / platform for the logged-in device.

Prices live in Play Console / App Store Connect only; the server
never defines or returns a price. Product ids map to tiers below.

Configuration (environment only, never the settings table — these
are credentials):

Google:
  GOOGLE_PLAY_SERVICE_ACCOUNT_JSON  service-account JSON (raw JSON
      string, or a path to the JSON file). Needs the
      androidpublisher scope and Play Console permission to view
      financial data / manage orders for the app.
  GOOGLE_PLAY_PACKAGE_NAME          e.g. com.example.penpal
  GOOGLE_PLAY_RTDN_SECRET           optional shared secret for the
      RTDN push endpoint; when set, requests must present it as the
      X-RTDN-Secret header or ?secret= query parameter. Strongly
      recommended (or front the endpoint with Pub/Sub OIDC).

Apple (note: there is no iOS app project yet — this backend path is
ready for when one exists; it stays 503 until configured):
  APPLE_ISSUER_ID / APPLE_KEY_ID / APPLE_PRIVATE_KEY (.p8 PEM,
      literal \\n escapes accepted) / APPLE_BUNDLE_ID
  APPLE_ROOT_CA_PEM                 Apple Root CA (G3) certificate,
      PEM text or a path. Required to verify client JWS and Server
      Notifications; without it those paths return 503.
  APPLE_ENVIRONMENT                 optional: production | sandbox.
      Default: try production, fall back to sandbox on 404.

Unconfigured stores return 503 billing_not_configured — verification
never pretends to succeed.

Status semantics: `canceled` means auto-renew is off but the paid
period has not ended (Google SUBSCRIPTION_STATE_CANCELED / Apple
AUTO_RENEW_DISABLED); the tier is kept until expires_at, matching
both stores. `refunded` (revoke/refund) ends entitlement at once.
`grace` keeps the tier; `on_hold` / `expired` do not.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import httpx
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, utils
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from . import database
from .auth import get_current_device
from .errors import ApiError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/billing", tags=["billing"])

# Store product id -> entitlement tier. The same ids are created in
# Play Console and App Store Connect; prices are set there, not here.
PRODUCT_TIERS: dict[str, str] = {
    "penpal_member_monthly": "member",
    "penpal_member_yearly": "member",
    "penpal_premium_monthly": "premium",
    "penpal_premium_yearly": "premium",
}

_TIER_RANK = {"free": 0, "member": 1, "premium": 2}
# Statuses that keep the tier while expires_at is in the future.
# `canceled` = auto-renew off, paid period still running.
_ENTITLED_STATUSES = {"active", "grace", "canceled"}


# ---------- entitlement ----------

def _parse_dt(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _is_entitled(sub: dict, now: datetime) -> bool:
    if sub["status"] not in _ENTITLED_STATUSES:
        return False
    expires = _parse_dt(sub.get("expires_at"))
    return expires is not None and expires > now


def entitlement(device_id: str, now: datetime | None = None) -> dict:
    """Real subscription state for a device. Tier is the best
    unexpired active/grace/canceled subscription, else free. When
    nothing is entitled, the most recently updated subscription (if
    any) still describes status/expiry for display."""
    now = now or datetime.now(timezone.utc)
    subs = database.list_subscriptions(device_id)
    entitled = [s for s in subs if _is_entitled(s, now)]
    if entitled:
        best = max(
            entitled,
            key=lambda s: (_TIER_RANK[s["tier"]],
                           _parse_dt(s["expires_at"]) or now),
        )
        return {
            "tier": best["tier"],
            "plan": best["tier"],
            "entitled": True,
            "status": best["status"],
            "product_id": best["product_id"],
            "platform": best["platform"],
            "expires_at": best["expires_at"],
            "auto_renew": bool(best["auto_renew"]),
        }
    latest = subs[0] if subs else None
    return {
        "tier": "free",
        "plan": "free",
        "entitled": False,
        "status": latest["status"] if latest else "none",
        "product_id": latest["product_id"] if latest else None,
        "platform": latest["platform"] if latest else None,
        "expires_at": latest["expires_at"] if latest else None,
        "auto_renew": bool(latest["auto_renew"]) if latest else False,
    }


def current_tier(device_id: str, now: datetime | None = None) -> str:
    """The tier a device is actually entitled to right now, derived
    from the subscriptions table — never from devices.plan."""
    return entitlement(device_id, now=now)["tier"]


def _sync_plan_cache(device_id: str) -> None:
    database._sync_device_plan_from_subscription(
        device_id, current_tier(device_id),
    )


def _apply_subscription(device_id: str, **fields) -> dict:
    """Write a store-verified subscription and mirror the resulting
    tier into the devices.plan cache. The only write path."""
    try:
        database.upsert_subscription(device_id=device_id, **fields)
    except ValueError as e:
        if "bound to another device" in str(e):
            raise ApiError(
                409, "billing_subscription_bound",
                "subscription is bound to another device",
            ) from e
        raise
    _sync_plan_cache(device_id)
    return entitlement(device_id)


def _apply_notification_update(sub: dict, **fields) -> dict:
    updated = database.update_subscription(sub["id"], **fields)
    _sync_plan_cache(sub["device_id"])
    return updated


def _token_hash(purchase_token: str) -> str:
    return hashlib.sha256(purchase_token.encode()).hexdigest()


def _require_product(product_id: str) -> str:
    tier = PRODUCT_TIERS.get(product_id)
    if tier is None:
        raise ApiError(
            400, "billing_unknown_product",
            f"unknown product id: {product_id}",
        )
    return tier


def _not_configured(store: str) -> ApiError:
    return ApiError(
        503, "billing_not_configured",
        f"{store} billing is not configured on the server",
    )


# ---------- shared HTTP / JWT helpers ----------

def _http_json(method: str, url: str, *, headers: dict | None = None,
               json_body: dict | None = None,
               form: dict | None = None) -> tuple[int, dict | None]:
    """One store HTTP call. Tests monkeypatch the _google_fetch_* /
    _apple_fetch_* wrappers above this, not the network."""
    try:
        with httpx.Client(timeout=30.0, trust_env=False) as client:
            resp = client.request(
                method, url, headers=headers, json=json_body, data=form,
            )
    except httpx.HTTPError as e:
        raise ApiError(
            502, "billing_upstream_error",
            f"store API request failed: {e}",
        ) from e
    try:
        body = resp.json()
    except ValueError:
        body = None
    return resp.status_code, body if isinstance(body, dict) else None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign_jwt(header: dict, payload: dict, key, algorithm: str) -> str:
    signing_input = (
        f"{_b64url(json.dumps(header).encode())}."
        f"{_b64url(json.dumps(payload).encode())}"
    ).encode()
    if algorithm == "RS256":
        signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    elif algorithm == "ES256":
        der = key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r, s = utils.decode_dss_signature(der)
        signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    else:  # pragma: no cover - internal misuse only
        raise ValueError(f"unsupported JWT algorithm {algorithm}")
    return f"{signing_input.decode()}.{_b64url(signature)}"


# ---------- Google Play ----------

_GOOGLE_TOKEN_CACHE: dict[str, tuple[str, float]] = {}

# subscriptionsv2 subscriptionState -> our status.
_GOOGLE_STATE_MAP = {
    "SUBSCRIPTION_STATE_ACTIVE": "active",
    "SUBSCRIPTION_STATE_CANCELED": "canceled",
    "SUBSCRIPTION_STATE_IN_GRACE_PERIOD": "grace",
    "SUBSCRIPTION_STATE_ON_HOLD": "on_hold",
    "SUBSCRIPTION_STATE_PAUSED": "on_hold",
    "SUBSCRIPTION_STATE_EXPIRED": "expired",
    "SUBSCRIPTION_STATE_PENDING": "on_hold",
    "SUBSCRIPTION_STATE_PENDING_PURCHASE_CANCELED": "expired",
}


def _google_config() -> tuple[dict, str]:
    raw = os.environ.get("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON", "").strip()
    package = os.environ.get("GOOGLE_PLAY_PACKAGE_NAME", "").strip()
    if not raw or not package:
        raise _not_configured("Google Play")
    try:
        if raw.startswith("{"):
            account = json.loads(raw)
        else:
            account = json.loads(Path(raw).read_text())
    except (ValueError, OSError) as e:
        logger.error("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON is unreadable: %s", e)
        raise _not_configured("Google Play") from e
    if not account.get("client_email") or not account.get("private_key"):
        raise _not_configured("Google Play")
    return account, package


def google_configured() -> bool:
    try:
        _google_config()
    except ApiError:
        return False
    return True


def _google_access_token(account: dict) -> str:
    cached = _GOOGLE_TOKEN_CACHE.get(account["client_email"])
    if cached and cached[1] > time.time() + 60:
        return cached[0]
    now = int(time.time())
    token_uri = account.get("token_uri") or "https://oauth2.googleapis.com/token"
    key = serialization.load_pem_private_key(
        account["private_key"].encode(), password=None,
    )
    assertion = _sign_jwt(
        {"alg": "RS256", "typ": "JWT"},
        {
            "iss": account["client_email"],
            "scope": "https://www.googleapis.com/auth/androidpublisher",
            "aud": token_uri,
            "iat": now,
            "exp": now + 3600,
        },
        key, "RS256",
    )
    status, body = _http_json(
        "POST", token_uri,
        form={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": assertion,
        },
    )
    if status != 200 or not body or not body.get("access_token"):
        raise ApiError(
            502, "billing_upstream_error",
            "Google service-account token request failed",
        )
    expires = time.time() + int(body.get("expires_in") or 3600)
    _GOOGLE_TOKEN_CACHE[account["client_email"]] = (body["access_token"], expires)
    return body["access_token"]


def _google_fetch_subscription(purchase_token: str) -> dict:
    """subscriptionsv2.get — the authoritative Google state.
    Monkeypatched in tests."""
    account, package = _google_config()
    access_token = _google_access_token(account)
    url = (
        "https://androidpublisher.googleapis.com/androidpublisher/v3"
        f"/applications/{quote(package, safe='')}"
        f"/purchases/subscriptionsv2/tokens/{quote(purchase_token, safe='')}"
    )
    status, body = _http_json(
        "GET", url, headers={"Authorization": f"Bearer {access_token}"},
    )
    if status in (404, 410):
        raise ApiError(
            400, "billing_purchase_not_found",
            "Google Play has no such purchase token",
        )
    if status != 200 or body is None:
        raise ApiError(
            502, "billing_upstream_error",
            f"Google Play subscription lookup failed ({status})",
        )
    return body


def _google_acknowledge(purchase_token: str, product_id: str) -> None:
    """purchases.subscriptions.acknowledge. Unacknowledged purchases
    are auto-refunded by Google after ~3 days, so this runs on every
    verify while acknowledgement is pending. Monkeypatched in tests."""
    account, package = _google_config()
    access_token = _google_access_token(account)
    url = (
        "https://androidpublisher.googleapis.com/androidpublisher/v3"
        f"/applications/{quote(package, safe='')}"
        f"/purchases/subscriptions/{quote(product_id, safe='')}"
        f"/tokens/{quote(purchase_token, safe='')}:acknowledge"
    )
    status, _body = _http_json(
        "POST", url,
        headers={"Authorization": f"Bearer {access_token}"},
        json_body={},
    )
    if status != 200:
        raise ApiError(
            502, "billing_upstream_error",
            f"Google Play acknowledge failed ({status})",
        )


def _google_state_fields(payload: dict, product_id: str) -> dict:
    """Map a subscriptionsv2 payload to subscription-row fields for
    the claimed product. The product must be among the line items —
    a token for a different product never grants this tier."""
    line_items = payload.get("lineItems") or []
    item = next(
        (li for li in line_items if li.get("productId") == product_id),
        None,
    )
    if item is None:
        raise ApiError(
            400, "billing_product_mismatch",
            "purchase token does not contain the claimed product",
        )
    state = payload.get("subscriptionState") or ""
    status = _GOOGLE_STATE_MAP.get(state)
    if status is None:
        raise ApiError(
            502, "billing_upstream_error",
            f"unknown Google subscriptionState: {state or '(missing)'}",
        )
    auto_renew = (
        (item.get("autoRenewingPlan") or {}).get("autoRenewEnabled")
    )
    if auto_renew is None:
        auto_renew = status in ("active", "grace")
    return {
        "status": status,
        "expires_at": item.get("expiryTime"),
        "auto_renew": bool(auto_renew),
        # Google identity is the purchase-token hash. latestOrderId
        # changes every renewal, so it is never an identity key.
        "original_transaction_id": None,
        "acknowledgement_pending": (
            payload.get("acknowledgementState")
            == "ACKNOWLEDGEMENT_STATE_PENDING"
        ),
        "obfuscated_account_id": (
            (payload.get("externalAccountIdentifiers") or {})
            .get("obfuscatedExternalAccountId")
        ),
    }


class GoogleVerifyIn(BaseModel):
    purchase_token: str
    product_id: str


@router.post("/google/verify")
def google_verify(body: GoogleVerifyIn,
                  device_id: str = Depends(get_current_device)):
    tier = _require_product(body.product_id)
    if not body.purchase_token.strip():
        raise ApiError(
            400, "billing_purchase_not_found", "purchase_token is empty",
        )
    payload = _google_fetch_subscription(body.purchase_token)
    fields = _google_state_fields(payload, body.product_id)
    # If the client set obfuscatedExternalAccountId (it should set it
    # to the device_id, or its SHA256), it must match this device —
    # a token bought for another account grants nothing here.
    obfuscated = fields.pop("obfuscated_account_id")
    if obfuscated and obfuscated not in (
        device_id, hashlib.sha256(device_id.encode()).hexdigest(),
    ):
        raise ApiError(
            403, "billing_account_mismatch",
            "purchase is bound to a different account",
        )
    acknowledgement_pending = fields.pop("acknowledgement_pending")
    result = _apply_subscription(
        device_id,
        platform="google",
        product_id=body.product_id,
        tier=tier,
        purchase_token_hash=_token_hash(body.purchase_token),
        **fields,
    )
    acknowledged = not acknowledgement_pending
    if acknowledgement_pending:
        try:
            _google_acknowledge(body.purchase_token, body.product_id)
            acknowledged = True
        except ApiError:
            # Entitlement is already recorded; the client re-verifies
            # on next launch and acknowledgement is retried then.
            logger.warning(
                "Google acknowledge failed for device %s; will retry "
                "on next verify", device_id,
            )
    return {**result, "acknowledged": acknowledged}


# RTDN subscriptionNotification.notificationType -> (status, auto_renew)
# auto_renew None = leave unchanged. This mapping is only the
# fallback when the authoritative re-fetch is unavailable.
_RTDN_TYPE_MAP: dict[int, tuple[str | None, bool | None]] = {
    1: ("active", True),      # SUBSCRIPTION_RECOVERED
    2: ("active", True),      # SUBSCRIPTION_RENEWED
    3: ("canceled", False),   # SUBSCRIPTION_CANCELED (paid period runs on)
    4: ("active", True),      # SUBSCRIPTION_PURCHASED
    5: ("on_hold", None),     # SUBSCRIPTION_ON_HOLD
    6: ("grace", True),       # SUBSCRIPTION_IN_GRACE_PERIOD
    7: ("active", True),      # SUBSCRIPTION_RESTARTED
    8: (None, None),          # SUBSCRIPTION_PRICE_CHANGE_CONFIRMED
    9: (None, None),          # SUBSCRIPTION_DEFERRED
    10: ("on_hold", None),    # SUBSCRIPTION_PAUSED
    11: (None, None),         # SUBSCRIPTION_PAUSE_SCHEDULE_CHANGED
    12: ("refunded", False),  # SUBSCRIPTION_REVOKED
    13: ("expired", False),   # SUBSCRIPTION_EXPIRED
    20: ("expired", False),   # SUBSCRIPTION_PENDING_PURCHASE_CANCELED
}


@router.post("/google/rtdn")
async def google_rtdn(request: Request):
    """Pub/Sub push receiver for Real-time Developer Notifications.
    No device auth (Google calls this); guarded by the optional
    shared secret. Unknown purchase tokens are acknowledged with
    200 so Pub/Sub stops retrying — entitlement for them is created
    by the client's verify call, which binds the device."""
    secret = os.environ.get("GOOGLE_PLAY_RTDN_SECRET", "").strip()
    if secret:
        presented = (
            request.headers.get("x-rtdn-secret")
            or request.query_params.get("secret")
            or ""
        )
        if not hmac.compare_digest(presented, secret):
            raise ApiError(
                401, "billing_unauthorized",
                "RTDN shared secret mismatch",
            )
    try:
        envelope = await request.json()
        data = base64.b64decode(envelope["message"]["data"])
        notification = json.loads(data)
    except (ValueError, KeyError, TypeError) as e:
        raise ApiError(
            400, "billing_invalid_notification",
            "RTDN payload is not a Pub/Sub push envelope",
        ) from e

    if "testNotification" in notification:
        return {"ok": True, "ignored": "test_notification"}

    voided = notification.get("voidedPurchaseNotification") or {}
    sub_note = notification.get("subscriptionNotification") or {}
    purchase_token = (
        sub_note.get("purchaseToken") or voided.get("purchaseToken")
    )
    if not purchase_token:
        return {"ok": True, "ignored": "no_purchase_token"}
    sub = database.get_subscription_by_token_hash(
        "google", _token_hash(purchase_token),
    )
    if sub is None:
        logger.info("RTDN for unknown purchase token; ignoring")
        return {"ok": True, "ignored": "unknown_purchase_token"}

    if voided:
        _apply_notification_update(
            sub, status="refunded", auto_renew=False,
            expires_at=datetime.now(timezone.utc).isoformat(),
        )
        return {"ok": True, "status": "refunded"}

    # Preferred path: re-fetch authoritative state from Google.
    if google_configured():
        try:
            payload = _google_fetch_subscription(purchase_token)
            product_id = sub_note.get("subscriptionId") or sub["product_id"]
            fields = _google_state_fields(payload, product_id)
            fields.pop("acknowledgement_pending", None)
            fields.pop("obfuscated_account_id", None)
            _apply_subscription(
                sub["device_id"],
                platform="google",
                product_id=product_id,
                tier=_require_product(product_id),
                purchase_token_hash=_token_hash(purchase_token),
                **fields,
            )
            return {"ok": True, "status": fields["status"]}
        except ApiError as e:
            logger.warning(
                "RTDN authoritative re-fetch failed (%s); applying "
                "notification type mapping", e.detail,
            )

    notification_type = sub_note.get("notificationType")
    status, auto_renew = _RTDN_TYPE_MAP.get(notification_type, (None, None))
    if status is None:
        return {"ok": True, "ignored": f"notification_type_{notification_type}"}
    fields: dict = {"status": status}
    if auto_renew is not None:
        fields["auto_renew"] = auto_renew
    if status == "refunded":
        fields["expires_at"] = datetime.now(timezone.utc).isoformat()
    _apply_notification_update(sub, **fields)
    return {"ok": True, "status": status}


# ---------- Apple App Store ----------

def _apple_config() -> dict:
    config = {
        "issuer_id": os.environ.get("APPLE_ISSUER_ID", "").strip(),
        "key_id": os.environ.get("APPLE_KEY_ID", "").strip(),
        "private_key": os.environ.get("APPLE_PRIVATE_KEY", "").strip(),
        "bundle_id": os.environ.get("APPLE_BUNDLE_ID", "").strip(),
    }
    if not all(config.values()):
        raise _not_configured("App Store")
    return config


def apple_configured() -> bool:
    try:
        _apple_config()
    except ApiError:
        return False
    return True


def _apple_jwt(config: dict) -> str:
    pem = config["private_key"].replace("\\n", "\n")
    try:
        key = serialization.load_pem_private_key(pem.encode(), password=None)
    except ValueError as e:
        raise _not_configured("App Store") from e
    now = int(time.time())
    return _sign_jwt(
        {"alg": "ES256", "kid": config["key_id"], "typ": "JWT"},
        {
            "iss": config["issuer_id"],
            "iat": now,
            "exp": now + 20 * 60,
            "aud": "appstoreconnect-v1",
            "bid": config["bundle_id"],
        },
        key, "ES256",
    )


def _decode_jws_payload(jws: str) -> dict:
    try:
        _header, payload, _sig = jws.split(".")
        return json.loads(_b64url_decode(payload))
    except (ValueError, TypeError) as e:
        raise ApiError(
            400, "billing_invalid_notification",
            "malformed JWS payload",
        ) from e


# Apple JWS certificate markers (App Store Server Library spec):
# leaf cert OID and WWDR intermediate OID.
_APPLE_LEAF_OID = "1.2.840.113635.100.6.11.1"
_APPLE_INTERMEDIATE_OID = "1.2.840.113635.100.6.2.1"


def _apple_root_cert():
    raw = os.environ.get("APPLE_ROOT_CA_PEM", "").strip()
    if not raw:
        raise _not_configured("App Store (APPLE_ROOT_CA_PEM)")
    pem = raw.replace("\\n", "\n")
    try:
        if "BEGIN CERTIFICATE" in pem:
            return x509.load_pem_x509_certificate(pem.encode())
        return x509.load_pem_x509_certificate(Path(raw).read_bytes())
    except (ValueError, OSError) as e:
        logger.error("APPLE_ROOT_CA_PEM is unreadable: %s", e)
        raise _not_configured("App Store (APPLE_ROOT_CA_PEM)") from e


def _cert_has_oid(cert, oid: str) -> bool:
    return any(ext.oid.dotted_string == oid for ext in cert.extensions)


def _verify_cert_signed_by(cert, issuer) -> None:
    issuer.public_key().verify(
        cert.signature, cert.tbs_certificate_bytes,
        ec.ECDSA(cert.signature_hash_algorithm),
    )


def _verify_apple_jws(jws: str) -> dict:
    """Strictly verify an Apple-signed JWS (client
    signedTransactionInfo / Server Notifications signedPayload):
    x5c chain to the configured Apple root CA, Apple leaf /
    intermediate OID markers, certificate validity, ES256 signature.
    Without a configured root this is 503 — unverified payloads are
    never accepted."""
    root = _apple_root_cert()
    try:
        header_b64, payload_b64, signature_b64 = jws.split(".")
        header = json.loads(_b64url_decode(header_b64))
        payload = json.loads(_b64url_decode(payload_b64))
        signature = _b64url_decode(signature_b64)
    except (ValueError, TypeError) as e:
        raise ApiError(
            401, "billing_invalid_signature", "malformed JWS",
        ) from e
    if header.get("alg") != "ES256" or not header.get("x5c"):
        raise ApiError(
            401, "billing_invalid_signature",
            "JWS must be ES256 with an x5c certificate chain",
        )
    try:
        chain = [
            x509.load_der_x509_certificate(base64.b64decode(cert_b64))
            for cert_b64 in header["x5c"]
        ]
    except ValueError as e:
        raise ApiError(
            401, "billing_invalid_signature",
            "x5c certificate chain is unparsable",
        ) from e
    now = datetime.now(timezone.utc)
    try:
        for cert in chain:
            if not (cert.not_valid_before_utc <= now
                    <= cert.not_valid_after_utc):
                raise ApiError(
                    401, "billing_invalid_signature",
                    "certificate in x5c chain is expired or not yet valid",
                )
        for cert, issuer in zip(chain, chain[1:]):
            _verify_cert_signed_by(cert, issuer)
        last = chain[-1]
        if last.fingerprint(hashes.SHA256()) != root.fingerprint(hashes.SHA256()):
            _verify_cert_signed_by(last, root)
        # The configured root itself must be self-signed.
        _verify_cert_signed_by(root, root)
    except InvalidSignature as e:
        raise ApiError(
            401, "billing_invalid_signature",
            "x5c certificate chain does not verify to the Apple root CA",
        ) from e
    if not _cert_has_oid(chain[0], _APPLE_LEAF_OID):
        raise ApiError(
            401, "billing_invalid_signature",
            "leaf certificate lacks the Apple JWS marker OID",
        )
    if len(chain) > 1 and not _cert_has_oid(chain[1], _APPLE_INTERMEDIATE_OID):
        raise ApiError(
            401, "billing_invalid_signature",
            "intermediate certificate lacks the Apple WWDR marker OID",
        )
    if len(signature) != 64:
        raise ApiError(
            401, "billing_invalid_signature", "ES256 signature must be 64 bytes",
        )
    der = utils.encode_dss_signature(
        int.from_bytes(signature[:32], "big"),
        int.from_bytes(signature[32:], "big"),
    )
    try:
        chain[0].public_key().verify(
            der, f"{header_b64}.{payload_b64}".encode(),
            ec.ECDSA(hashes.SHA256()),
        )
    except InvalidSignature as e:
        raise ApiError(
            401, "billing_invalid_signature", "JWS signature is invalid",
        ) from e
    return payload


def _apple_fetch_transaction(transaction_id: str) -> dict:
    """App Store Server API: Get Transaction Info, then Get All
    Subscription Statuses for status/auto-renew. The transaction
    JWS arrives over TLS from Apple in response to our signed
    request, so it is decoded directly (when a root CA is
    configured it is additionally chain-verified). Returns
    {transaction, status, auto_renew}. Monkeypatched in tests."""
    config = _apple_config()
    token = _apple_jwt(config)
    headers = {"Authorization": f"Bearer {token}"}
    environment = os.environ.get("APPLE_ENVIRONMENT", "").strip().lower()
    bases = {
        "production": "https://api.storekit.itunes.apple.com",
        "sandbox": "https://api.storekit-sandbox.itunes.apple.com",
    }
    order = [environment] if environment in bases else ["production", "sandbox"]
    body = None
    base = None
    for env_name in order:
        base = bases[env_name]
        status, body = _http_json(
            "GET",
            f"{base}/inApps/v1/transactions/{quote(transaction_id, safe='')}",
            headers=headers,
        )
        if status == 200 and body and body.get("signedTransactionInfo"):
            break
        if status != 404:
            raise ApiError(
                502, "billing_upstream_error",
                f"App Store transaction lookup failed ({status})",
            )
        body = None
    if not body:
        raise ApiError(
            400, "billing_purchase_not_found",
            "App Store has no such transaction id",
        )
    signed = body["signedTransactionInfo"]
    if os.environ.get("APPLE_ROOT_CA_PEM", "").strip():
        transaction = _verify_apple_jws(signed)
    else:
        transaction = _decode_jws_payload(signed)

    # Subscription status + auto-renew (best effort; the transaction
    # alone still proves purchase + expiry).
    sub_status = None
    auto_renew = None
    original_id = transaction.get("originalTransactionId")
    if original_id:
        status, statuses = _http_json(
            "GET",
            f"{base}/inApps/v1/subscriptions/{quote(str(original_id), safe='')}",
            headers=headers,
        )
        if status == 200 and statuses:
            for group in statuses.get("data") or []:
                for last in group.get("lastTransactions") or []:
                    if str(last.get("originalTransactionId")) != str(original_id):
                        continue
                    sub_status = last.get("status")
                    renewal = last.get("signedRenewalInfo")
                    if renewal:
                        info = _decode_jws_payload(renewal)
                        if info.get("autoRenewStatus") is not None:
                            auto_renew = bool(info["autoRenewStatus"])
    return {
        "transaction": transaction,
        "status": sub_status,
        "auto_renew": auto_renew,
    }


# App Store subscription status codes -> our status.
_APPLE_STATUS_MAP = {
    1: "active",     # active
    2: "expired",    # expired
    3: "on_hold",    # billing retry (no grace entitlement granted)
    4: "grace",      # billing grace period
    5: "refunded",   # revoked
}


def _apple_transaction_fields(
    transaction: dict, *, status_code: int | None = None,
    auto_renew: bool | None = None,
) -> dict:
    """Map a decoded JWSTransaction to subscription-row fields,
    checking bundle + product. Caller checks configuration first."""
    bundle_id = os.environ.get("APPLE_BUNDLE_ID", "").strip()
    if bundle_id and transaction.get("bundleId") != bundle_id:
        raise ApiError(
            403, "billing_account_mismatch",
            "transaction belongs to a different bundle id",
        )
    product_id = transaction.get("productId") or ""
    tier = _require_product(product_id)
    original_id = transaction.get("originalTransactionId")
    if not original_id:
        raise ApiError(
            400, "billing_invalid_notification",
            "transaction has no originalTransactionId",
        )
    expires_ms = transaction.get("expiresDate")
    expires_at = (
        datetime.fromtimestamp(expires_ms / 1000, tz=timezone.utc).isoformat()
        if expires_ms else None
    )
    if transaction.get("revocationDate"):
        status = "refunded"
        expires_at = datetime.fromtimestamp(
            transaction["revocationDate"] / 1000, tz=timezone.utc,
        ).isoformat()
        auto_renew = False
    elif status_code is not None and status_code in _APPLE_STATUS_MAP:
        status = _APPLE_STATUS_MAP[status_code]
        if status == "expired":
            auto_renew = False
        elif auto_renew is False and status == "active":
            # Auto-renew off but period running = canceled semantics.
            status = "canceled"
    else:
        expires = _parse_dt(expires_at)
        if expires is not None and expires > datetime.now(timezone.utc):
            status = "canceled" if auto_renew is False else "active"
        else:
            status = "expired"
            auto_renew = False
    if auto_renew is None:
        auto_renew = status in ("active", "grace")
    return {
        "product_id": product_id,
        "tier": tier,
        "original_transaction_id": str(original_id),
        "status": status,
        "expires_at": expires_at,
        "auto_renew": bool(auto_renew),
    }


class AppleVerifyIn(BaseModel):
    transaction_id: str | None = None
    jws: str | None = None
    signed_transaction_info: str | None = None


@router.post("/apple/verify")
def apple_verify(body: AppleVerifyIn,
                 device_id: str = Depends(get_current_device)):
    signed = body.jws or body.signed_transaction_info
    if signed:
        # Client-supplied JWS: full chain verification, and the
        # bundle id must be configured so it can be checked.
        if not os.environ.get("APPLE_BUNDLE_ID", "").strip():
            raise _not_configured("App Store")
        transaction = _verify_apple_jws(signed)
        fields = _apple_transaction_fields(transaction)
    elif body.transaction_id:
        fetched = _apple_fetch_transaction(body.transaction_id)
        fields = _apple_transaction_fields(
            fetched["transaction"],
            status_code=fetched.get("status"),
            auto_renew=fetched.get("auto_renew"),
        )
    else:
        raise ApiError(
            400, "billing_purchase_not_found",
            "transaction_id or jws is required",
        )
    return _apply_subscription(
        device_id, platform="apple", purchase_token_hash=None, **fields,
    )


# Server Notifications V2 notificationType (+subtype) handling.
# Returns (status, auto_renew); None = leave unchanged / ignore.
def _apple_notification_status(
    notification_type: str, subtype: str | None,
    transaction: dict, renewal_info: dict,
) -> tuple[str | None, bool | None]:
    auto_renew_status = renewal_info.get("autoRenewStatus")
    auto_renew = (
        bool(auto_renew_status) if auto_renew_status is not None else None
    )
    if notification_type in (
        "SUBSCRIBED", "DID_RENEW", "OFFER_REDEEMED", "RENEWAL_EXTENDED",
        "DID_CHANGE_RENEWAL_PREF",
    ):
        if auto_renew is False:
            return "canceled", False
        return "active", True if auto_renew is None else auto_renew
    if notification_type == "DID_CHANGE_RENEWAL_STATUS":
        if subtype == "AUTO_RENEW_DISABLED" or auto_renew is False:
            return "canceled", False
        return "active", True
    if notification_type == "DID_FAIL_TO_RENEW":
        if subtype == "GRACE_PERIOD":
            return "grace", auto_renew
        return "on_hold", auto_renew
    if notification_type == "GRACE_PERIOD_EXPIRED":
        return "on_hold", auto_renew
    if notification_type == "EXPIRED":
        return "expired", False
    if notification_type in ("REFUND", "REVOKE"):
        return "refunded", False
    # PRICE_INCREASE, CONSUMPTION_REQUEST, TEST, ...: no state change.
    return None, None


class AppleNotificationIn(BaseModel):
    signedPayload: str


@router.post("/apple/notifications")
def apple_notifications(body: AppleNotificationIn):
    """App Store Server Notifications V2. The signedPayload chain
    is verified against APPLE_ROOT_CA_PEM; unconfigured = 503,
    invalid = 401 — never applied unverified. Unknown original
    transaction ids are acknowledged (the client's verify call
    creates the row and binds the device)."""
    payload = _verify_apple_jws(body.signedPayload)
    notification_type = payload.get("notificationType") or ""
    if notification_type == "TEST":
        return {"ok": True, "ignored": "test_notification"}
    data = payload.get("data") or {}
    bundle_id = os.environ.get("APPLE_BUNDLE_ID", "").strip()
    if bundle_id and data.get("bundleId") not in (None, bundle_id):
        raise ApiError(
            403, "billing_account_mismatch",
            "notification belongs to a different bundle id",
        )
    signed_txn = data.get("signedTransactionInfo")
    if not signed_txn:
        return {"ok": True, "ignored": "no_transaction_info"}
    transaction = _verify_apple_jws(signed_txn)
    renewal_info = {}
    if data.get("signedRenewalInfo"):
        renewal_info = _verify_apple_jws(data["signedRenewalInfo"])
    original_id = transaction.get("originalTransactionId")
    sub = (
        database.get_subscription_by_original_transaction_id(
            "apple", str(original_id),
        )
        if original_id else None
    )
    if sub is None:
        logger.info("Apple notification for unknown transaction; ignoring")
        return {"ok": True, "ignored": "unknown_transaction"}
    status, auto_renew = _apple_notification_status(
        notification_type, payload.get("subtype"),
        transaction, renewal_info,
    )
    if status is None:
        return {"ok": True, "ignored": notification_type or "unknown_type"}
    # Refresh product/expiry from the verified transaction too (a
    # renewal or plan change carries the new values).
    fields = _apple_transaction_fields(
        transaction, auto_renew=auto_renew,
    )
    fields["status"] = status
    if auto_renew is not None:
        fields["auto_renew"] = auto_renew
    if status == "refunded" and not transaction.get("revocationDate"):
        fields["expires_at"] = datetime.now(timezone.utc).isoformat()
    _apply_notification_update(
        sub,
        status=fields["status"],
        expires_at=fields["expires_at"],
        auto_renew=fields["auto_renew"],
        product_id=fields["product_id"],
        tier=fields["tier"],
    )
    return {"ok": True, "status": status}


@router.get("/entitlement")
def get_entitlement(device_id: str = Depends(get_current_device)):
    return entitlement(device_id)
