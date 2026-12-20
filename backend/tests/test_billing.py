"""Store billing tests — Google Play + App Store, fully offline.

Store HTTP is mocked by monkeypatching billing's internal fetch
functions (_google_fetch_subscription / _google_acknowledge /
_apple_fetch_transaction); Apple JWS verification runs for real
against a locally generated root/intermediate/leaf chain carrying
Apple's marker OIDs. No real store is ever called.
"""
import base64
import hashlib
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-billing-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app.main import app  # noqa: E402
from app import billing, database  # noqa: E402

database.init_db()
client = TestClient(app)

_BILLING_ENV = (
    "GOOGLE_PLAY_SERVICE_ACCOUNT_JSON", "GOOGLE_PLAY_PACKAGE_NAME",
    "GOOGLE_PLAY_RTDN_SECRET", "APPLE_ISSUER_ID", "APPLE_KEY_ID",
    "APPLE_PRIVATE_KEY", "APPLE_BUNDLE_ID", "APPLE_ROOT_CA_PEM",
    "APPLE_ENVIRONMENT",
)


@pytest.fixture(autouse=True)
def _clean_billing_env(monkeypatch):
    for name in _BILLING_ENV:
        monkeypatch.delenv(name, raising=False)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _registered(email):
    from app import email_auth

    token, code, _png = email_auth.create_captcha()
    r = client.post("/api/v1/auth/register", json={
        "email": email, "password": "password123",
        "birth_date": "1996-06-15", "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
    })
    assert r.status_code == 200, r.text
    return r.json()["token"], r.json()["device_id"]


def _future(days=30):
    return datetime.now(timezone.utc) + timedelta(days=days)


def _google_payload(product_id, *, state="SUBSCRIPTION_STATE_ACTIVE",
                    expires=None, auto_renew=True,
                    ack="ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED"):
    return {
        "kind": "androidpublisher#subscriptionPurchaseV2",
        "subscriptionState": state,
        "latestOrderId": "GPA.1234-5678",
        "acknowledgementState": ack,
        "lineItems": [{
            "productId": product_id,
            "expiryTime": (expires or _future()).isoformat()
            .replace("+00:00", "Z"),
            "autoRenewingPlan": {"autoRenewEnabled": auto_renew},
        }],
    }


def _mock_google(monkeypatch, payload, ack_calls=None):
    monkeypatch.setattr(
        billing, "_google_fetch_subscription", lambda token: payload,
    )
    monkeypatch.setattr(
        billing, "_google_acknowledge",
        lambda token, product: (ack_calls.append((token, product))
                                if ack_calls is not None else None),
    )


def _verify_google(token, purchase_token, product_id):
    return client.post(
        "/api/v1/billing/google/verify",
        json={"purchase_token": purchase_token, "product_id": product_id},
        headers=_auth(token),
    )


def _entitlement(token):
    r = client.get("/api/v1/billing/entitlement", headers=_auth(token))
    assert r.status_code == 200, r.text
    return r.json()


def _rtdn(notification, **kwargs):
    envelope = {"message": {
        "data": base64.b64encode(json.dumps(notification).encode()).decode(),
        "messageId": "1",
    }, "subscription": "projects/x/subscriptions/y"}
    return client.post("/api/v1/billing/google/rtdn", json=envelope, **kwargs)


# ---------- Google verify ----------

def test_google_verify_grants_tier_and_acknowledges(monkeypatch):
    tok, device_id = _registered("billing-g1@example.com")
    ack_calls = []
    _mock_google(
        monkeypatch,
        _google_payload(
            "penpal_premium_monthly",
            ack="ACKNOWLEDGEMENT_STATE_PENDING",
        ),
        ack_calls,
    )
    r = _verify_google(tok, "purchase-token-g1", "penpal_premium_monthly")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["tier"] == "premium"
    assert body["entitled"] is True
    assert body["status"] == "active"
    assert body["platform"] == "google"
    assert body["auto_renew"] is True
    assert body["acknowledged"] is True
    assert ack_calls == [("purchase-token-g1", "penpal_premium_monthly")]
    assert billing.current_tier(device_id) == "premium"
    # devices.plan cache mirrored, membership status agrees
    assert database.get_device(device_id)["plan"] == "premium"
    r = client.get("/api/v1/membership/status", headers=_auth(tok))
    assert r.json()["plan"] == "premium"
    assert r.json()["daily_send_cap"] == 5


def test_google_token_stored_only_as_hash(monkeypatch):
    tok, device_id = _registered("billing-g2@example.com")
    _mock_google(monkeypatch, _google_payload("penpal_member_yearly"))
    r = _verify_google(tok, "super-secret-token-g2", "penpal_member_yearly")
    assert r.status_code == 200, r.text
    subs = database.list_subscriptions(device_id)
    assert len(subs) == 1
    assert subs[0]["purchase_token_hash"] == hashlib.sha256(
        b"super-secret-token-g2").hexdigest()
    assert all("super-secret-token-g2" not in str(v)
               for v in subs[0].values())


def test_google_expired_subscription_is_free(monkeypatch):
    tok, device_id = _registered("billing-g3@example.com")
    _mock_google(monkeypatch, _google_payload(
        "penpal_member_monthly",
        state="SUBSCRIPTION_STATE_EXPIRED",
        expires=_future(-1), auto_renew=False,
    ))
    r = _verify_google(tok, "purchase-token-g3", "penpal_member_monthly")
    assert r.status_code == 200, r.text
    assert r.json()["tier"] == "free"
    assert r.json()["status"] == "expired"
    assert billing.current_tier(device_id) == "free"


def test_active_but_past_expiry_is_free(monkeypatch):
    tok, device_id = _registered("billing-g4@example.com")
    _mock_google(monkeypatch, _google_payload(
        "penpal_member_monthly", expires=_future(-1),
    ))
    r = _verify_google(tok, "purchase-token-g4", "penpal_member_monthly")
    assert r.status_code == 200, r.text
    assert _entitlement(tok)["tier"] == "free"
    assert billing.current_tier(device_id) == "free"


def test_google_unknown_product_and_mismatch(monkeypatch):
    tok, _device_id = _registered("billing-g5@example.com")
    _mock_google(monkeypatch, _google_payload("penpal_member_monthly"))
    r = _verify_google(tok, "tok-g5", "penpal_unknown_monthly")
    assert r.status_code == 400
    assert r.json()["code"] == "billing_unknown_product"
    # Token is for member, client claims premium -> mismatch, no grant.
    r = _verify_google(tok, "tok-g5", "penpal_premium_monthly")
    assert r.status_code == 400
    assert r.json()["code"] == "billing_product_mismatch"
    assert _entitlement(tok)["tier"] == "free"


def test_google_verify_unconfigured_is_503():
    tok, _device_id = _registered("billing-g6@example.com")
    r = _verify_google(tok, "tok-g6", "penpal_member_monthly")
    assert r.status_code == 503
    assert r.json()["code"] == "billing_not_configured"
    assert _entitlement(tok)["tier"] == "free"


def test_subscription_cannot_move_to_another_device(monkeypatch):
    tok1, _d1 = _registered("billing-g7a@example.com")
    tok2, _d2 = _registered("billing-g7b@example.com")
    _mock_google(monkeypatch, _google_payload("penpal_member_monthly"))
    assert _verify_google(
        tok1, "shared-token-g7", "penpal_member_monthly").status_code == 200
    r = _verify_google(tok2, "shared-token-g7", "penpal_member_monthly")
    assert r.status_code == 409
    assert r.json()["code"] == "billing_subscription_bound"
    assert _entitlement(tok2)["tier"] == "free"


def test_no_direct_plan_flip_path():
    # The old set_device_plan grant path is gone, and the cache sync
    # refuses callers outside app.billing.
    assert not hasattr(database, "set_device_plan")
    tok, device_id = _registered("billing-g8@example.com")
    with pytest.raises(PermissionError):
        database._sync_device_plan_from_subscription(device_id, "premium")
    assert _entitlement(tok)["tier"] == "free"


# ---------- Google RTDN ----------

def test_rtdn_cancel_keeps_paid_period_then_refund_ends_it(monkeypatch):
    tok, device_id = _registered("billing-r1@example.com")
    _mock_google(monkeypatch, _google_payload("penpal_member_monthly"))
    assert _verify_google(
        tok, "rtdn-token-r1", "penpal_member_monthly").status_code == 200

    # SUBSCRIPTION_CANCELED: auto-renew off, tier kept until expiry.
    r = _rtdn({"subscriptionNotification": {
        "notificationType": 3, "purchaseToken": "rtdn-token-r1",
        "subscriptionId": "penpal_member_monthly",
    }})
    assert r.status_code == 200, r.text
    ent = _entitlement(tok)
    assert ent["status"] == "canceled"
    assert ent["auto_renew"] is False
    assert ent["tier"] == "member"

    # SUBSCRIPTION_REVOKED (refund): entitlement ends immediately.
    r = _rtdn({"subscriptionNotification": {
        "notificationType": 12, "purchaseToken": "rtdn-token-r1",
        "subscriptionId": "penpal_member_monthly",
    }})
    assert r.status_code == 200, r.text
    ent = _entitlement(tok)
    assert ent["status"] == "refunded"
    assert ent["tier"] == "free"
    assert billing.current_tier(device_id) == "free"


def test_rtdn_expired_and_unknown_token(monkeypatch):
    tok, _device_id = _registered("billing-r2@example.com")
    _mock_google(monkeypatch, _google_payload("penpal_member_monthly"))
    assert _verify_google(
        tok, "rtdn-token-r2", "penpal_member_monthly").status_code == 200
    r = _rtdn({"subscriptionNotification": {
        "notificationType": 13, "purchaseToken": "rtdn-token-r2",
        "subscriptionId": "penpal_member_monthly",
    }})
    assert r.status_code == 200
    assert _entitlement(tok)["tier"] == "free"
    # Unknown token: acknowledged so Pub/Sub stops retrying.
    r = _rtdn({"subscriptionNotification": {
        "notificationType": 2, "purchaseToken": "never-seen",
        "subscriptionId": "penpal_member_monthly",
    }})
    assert r.status_code == 200
    assert r.json()["ignored"] == "unknown_purchase_token"
    # Test notification.
    r = _rtdn({"testNotification": {"version": "1.0"}})
    assert r.status_code == 200


def test_rtdn_shared_secret_enforced(monkeypatch):
    monkeypatch.setenv("GOOGLE_PLAY_RTDN_SECRET", "rtdn-secret")
    note = {"testNotification": {"version": "1.0"}}
    assert _rtdn(note).status_code == 401
    assert _rtdn(note, headers={"X-RTDN-Secret": "wrong"}).status_code == 401
    r = _rtdn(note, headers={"X-RTDN-Secret": "rtdn-secret"})
    assert r.status_code == 200


# ---------- Apple ----------

def _apple_txn(product_id="penpal_premium_yearly", *,
               original_id="1000000000000001", expires=None, **extra):
    txn = {
        "transactionId": "2000000000000001",
        "originalTransactionId": original_id,
        "bundleId": "com.example.penpal",
        "productId": product_id,
        "expiresDate": int((expires or _future(365)).timestamp() * 1000),
        "type": "Auto-Renewable Subscription",
        "environment": "Sandbox",
    }
    txn.update(extra)
    return txn


def test_apple_verify_grants_tier(monkeypatch):
    tok, device_id = _registered("billing-a1@example.com")
    monkeypatch.setenv("APPLE_BUNDLE_ID", "com.example.penpal")
    monkeypatch.setattr(
        billing, "_apple_fetch_transaction",
        lambda txn_id: {
            "transaction": _apple_txn(), "status": 1, "auto_renew": True,
        },
    )
    r = client.post(
        "/api/v1/billing/apple/verify",
        json={"transaction_id": "2000000000000001"}, headers=_auth(tok),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["tier"] == "premium"
    assert body["platform"] == "apple"
    assert body["status"] == "active"
    assert billing.current_tier(device_id) == "premium"
    subs = database.list_subscriptions(device_id)
    assert subs[0]["original_transaction_id"] == "1000000000000001"
    assert subs[0]["purchase_token_hash"] is None


def test_apple_verify_unconfigured_is_503():
    tok, _device_id = _registered("billing-a2@example.com")
    r = client.post(
        "/api/v1/billing/apple/verify",
        json={"transaction_id": "123"}, headers=_auth(tok),
    )
    assert r.status_code == 503
    assert r.json()["code"] == "billing_not_configured"
    # Client JWS without a configured root CA is also refused, never
    # accepted unverified.
    r = client.post(
        "/api/v1/billing/apple/verify",
        json={"jws": "a.b.c"}, headers=_auth(tok),
    )
    assert r.status_code == 503
    assert _entitlement(tok)["tier"] == "free"


# --- Apple JWS chain fixtures (real verification, local CA) ---

def _make_apple_chain():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    def cert(subject, issuer_name, public_key, issuer_key, oid=None):
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name(
                [x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
            .issuer_name(x509.Name(
                [x509.NameAttribute(NameOID.COMMON_NAME, issuer_name)]))
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(datetime.now(timezone.utc) - timedelta(days=1))
            .not_valid_after(datetime.now(timezone.utc) + timedelta(days=30))
        )
        if oid:
            builder = builder.add_extension(
                x509.UnrecognizedExtension(
                    x509.ObjectIdentifier(oid), b"\x05\x00"),
                critical=False,
            )
        return builder.sign(issuer_key, hashes.SHA256())

    root_key = ec.generate_private_key(ec.SECP256R1())
    inter_key = ec.generate_private_key(ec.SECP256R1())
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    root = cert("Test Root CA", "Test Root CA",
                root_key.public_key(), root_key)
    inter = cert("Test WWDR", "Test Root CA", inter_key.public_key(),
                 root_key, oid=billing._APPLE_INTERMEDIATE_OID)
    leaf = cert("Test Leaf", "Test WWDR", leaf_key.public_key(),
                inter_key, oid=billing._APPLE_LEAF_OID)
    root_pem = root.public_bytes(serialization.Encoding.PEM).decode()
    return root_pem, leaf, inter, leaf_key


def _sign_apple_jws(payload, leaf, inter, leaf_key):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    def b64(data):
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = {
        "alg": "ES256",
        "x5c": [
            base64.b64encode(c.public_bytes(
                serialization.Encoding.DER)).decode()
            for c in (leaf, inter)
        ],
    }
    signing_input = (
        f"{b64(json.dumps(header).encode())}."
        f"{b64(json.dumps(payload).encode())}"
    ).encode()
    der = leaf_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der)
    signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"{signing_input.decode()}.{b64(signature)}"


def test_apple_notification_refund_updates_status(monkeypatch):
    tok, device_id = _registered("billing-a3@example.com")
    root_pem, leaf, inter, leaf_key = _make_apple_chain()
    monkeypatch.setenv("APPLE_BUNDLE_ID", "com.example.penpal")
    monkeypatch.setenv("APPLE_ROOT_CA_PEM", root_pem)
    monkeypatch.setattr(
        billing, "_apple_fetch_transaction",
        lambda txn_id: {
            "transaction": _apple_txn(original_id="1000000000000003"),
            "status": 1, "auto_renew": True,
        },
    )
    r = client.post(
        "/api/v1/billing/apple/verify",
        json={"transaction_id": "2000000000000003"}, headers=_auth(tok),
    )
    assert r.status_code == 200, r.text
    assert _entitlement(tok)["tier"] == "premium"

    txn = _apple_txn(original_id="1000000000000003")
    payload = {
        "notificationType": "REFUND",
        "notificationUUID": "00000000-0000-0000-0000-000000000001",
        "version": "2.0",
        "data": {
            "bundleId": "com.example.penpal",
            "environment": "Sandbox",
            "signedTransactionInfo": _sign_apple_jws(
                txn, leaf, inter, leaf_key),
            "signedRenewalInfo": _sign_apple_jws(
                {"autoRenewStatus": 0}, leaf, inter, leaf_key),
        },
    }
    r = client.post(
        "/api/v1/billing/apple/notifications",
        json={"signedPayload": _sign_apple_jws(
            payload, leaf, inter, leaf_key)},
    )
    assert r.status_code == 200, r.text
    ent = _entitlement(tok)
    assert ent["status"] == "refunded"
    assert ent["tier"] == "free"
    assert billing.current_tier(device_id) == "free"


def test_apple_notification_bad_signature_and_no_root(monkeypatch):
    root_pem, leaf, inter, leaf_key = _make_apple_chain()
    payload = {"notificationType": "TEST", "version": "2.0"}
    signed = _sign_apple_jws(payload, leaf, inter, leaf_key)

    # No root configured -> 503, never accepted.
    r = client.post(
        "/api/v1/billing/apple/notifications",
        json={"signedPayload": signed},
    )
    assert r.status_code == 503
    assert r.json()["code"] == "billing_not_configured"

    monkeypatch.setenv("APPLE_ROOT_CA_PEM", root_pem)
    # Tampered payload -> 401.
    head, _body, sig = signed.split(".")
    tampered_body = base64.urlsafe_b64encode(
        json.dumps({"notificationType": "REFUND"}).encode(),
    ).decode().rstrip("=")
    r = client.post(
        "/api/v1/billing/apple/notifications",
        json={"signedPayload": f"{head}.{tampered_body}.{sig}"},
    )
    assert r.status_code == 401
    assert r.json()["code"] == "billing_invalid_signature"
    # Genuine TEST notification passes verification.
    r = client.post(
        "/api/v1/billing/apple/notifications",
        json={"signedPayload": signed},
    )
    assert r.status_code == 200, r.text


def test_apple_client_jws_verify(monkeypatch):
    tok, _device_id = _registered("billing-a4@example.com")
    root_pem, leaf, inter, leaf_key = _make_apple_chain()
    monkeypatch.setenv("APPLE_BUNDLE_ID", "com.example.penpal")
    monkeypatch.setenv("APPLE_ROOT_CA_PEM", root_pem)
    signed = _sign_apple_jws(
        _apple_txn("penpal_member_monthly",
                   original_id="1000000000000004"),
        leaf, inter, leaf_key,
    )
    r = client.post(
        "/api/v1/billing/apple/verify",
        json={"jws": signed}, headers=_auth(tok),
    )
    assert r.status_code == 200, r.text
    assert r.json()["tier"] == "member"
    assert r.json()["platform"] == "apple"


def test_entitlement_requires_auth():
    assert client.get("/api/v1/billing/entitlement").status_code == 401
    assert client.post(
        "/api/v1/billing/google/verify",
        json={"purchase_token": "x", "product_id": "penpal_member_monthly"},
    ).status_code == 401


def test_rtdn_refetches_authoritative_state_when_configured(monkeypatch):
    tok, _device_id = _registered("billing-r3@example.com")
    _mock_google(monkeypatch, _google_payload("penpal_member_monthly"))
    assert _verify_google(
        tok, "rtdn-token-r3", "penpal_member_monthly").status_code == 200
    # With credentials configured, RTDN re-fetches from Google; the
    # fetched state (canceled) wins over the bare notification type.
    monkeypatch.setenv(
        "GOOGLE_PLAY_SERVICE_ACCOUNT_JSON",
        json.dumps({"client_email": "x@example.com",
                    "private_key": "dummy"}),
    )
    monkeypatch.setenv("GOOGLE_PLAY_PACKAGE_NAME", "com.example.penpal")
    _mock_google(monkeypatch, _google_payload(
        "penpal_member_monthly",
        state="SUBSCRIPTION_STATE_CANCELED", auto_renew=False,
    ))
    r = _rtdn({"subscriptionNotification": {
        "notificationType": 3, "purchaseToken": "rtdn-token-r3",
        "subscriptionId": "penpal_member_monthly",
    }})
    assert r.status_code == 200, r.text
    ent = _entitlement(tok)
    assert ent["status"] == "canceled"
    assert ent["tier"] == "member"


def test_grace_keeps_tier_on_hold_does_not():
    _tok, device_id = _registered("billing-s1@example.com")
    base = dict(
        device_id=device_id, platform="google",
        product_id="penpal_member_monthly", tier="member",
        purchase_token_hash=hashlib.sha256(b"s1-token").hexdigest(),
        original_transaction_id=None,
        expires_at=_future().isoformat(), auto_renew=True,
    )
    database.upsert_subscription(status="grace", **base)
    assert billing.current_tier(device_id) == "member"
    database.upsert_subscription(status="on_hold", **base)
    assert billing.current_tier(device_id) == "free"


def test_subscription_moves_on_anonymous_merge(monkeypatch):
    # Purchase verified on an anonymous device, then the user
    # registers: the subscription follows the email account.
    r = client.post("/api/v1/auth/device",
                    json={"device_id": "billing-anon-merge-1"})
    assert r.status_code == 200, r.text
    anon_tok = r.json()["token"]
    _mock_google(monkeypatch, _google_payload("penpal_member_monthly"))
    assert _verify_google(
        anon_tok, "merge-token-1", "penpal_member_monthly",
    ).status_code == 200
    from app import email_auth

    token, code, _png = email_auth.create_captcha()
    r = client.post("/api/v1/auth/register", json={
        "email": "billing-merge@example.com", "password": "password123",
        "birth_date": "1996-06-15", "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
        "device_id": "billing-anon-merge-1",
    })
    assert r.status_code == 200, r.text
    assert r.json()["plan"] == "member"
    assert _entitlement(r.json()["token"])["tier"] == "member"


def test_apple_notification_auto_renew_disabled_keeps_period(monkeypatch):
    tok, _device_id = _registered("billing-a5@example.com")
    root_pem, leaf, inter, leaf_key = _make_apple_chain()
    monkeypatch.setenv("APPLE_BUNDLE_ID", "com.example.penpal")
    monkeypatch.setenv("APPLE_ROOT_CA_PEM", root_pem)
    monkeypatch.setattr(
        billing, "_apple_fetch_transaction",
        lambda txn_id: {
            "transaction": _apple_txn(original_id="1000000000000005"),
            "status": 1, "auto_renew": True,
        },
    )
    r = client.post(
        "/api/v1/billing/apple/verify",
        json={"transaction_id": "2000000000000005"}, headers=_auth(tok),
    )
    assert r.status_code == 200, r.text
    payload = {
        "notificationType": "DID_CHANGE_RENEWAL_STATUS",
        "subtype": "AUTO_RENEW_DISABLED",
        "version": "2.0",
        "data": {
            "bundleId": "com.example.penpal",
            "signedTransactionInfo": _sign_apple_jws(
                _apple_txn(original_id="1000000000000005"),
                leaf, inter, leaf_key),
            "signedRenewalInfo": _sign_apple_jws(
                {"autoRenewStatus": 0}, leaf, inter, leaf_key),
        },
    }
    r = client.post(
        "/api/v1/billing/apple/notifications",
        json={"signedPayload": _sign_apple_jws(
            payload, leaf, inter, leaf_key)},
    )
    assert r.status_code == 200, r.text
    ent = _entitlement(tok)
    assert ent["status"] == "canceled"
    assert ent["auto_renew"] is False
    assert ent["tier"] == "premium"  # paid period still running
