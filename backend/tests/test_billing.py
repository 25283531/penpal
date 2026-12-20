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
    "APPLE_ENVIRONMENT", "BILLING_ENVIRONMENT",
)


@pytest.fixture(autouse=True)
def _clean_billing_env(monkeypatch):
    for name in _BILLING_ENV:
        monkeypatch.delenv(name, raising=False)
    # RTDN secret is mandatory (fail-closed); tests present it via
    # the _rtdn helper unless they override/delete it explicitly.
    monkeypatch.setenv("GOOGLE_PLAY_RTDN_SECRET", "test-rtdn-secret")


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
                    ack="ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED",
                    test_purchase=False):
    payload = {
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
    if test_purchase:
        payload["testPurchase"] = {}
    return payload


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
    kwargs.setdefault("headers", {"X-RTDN-Secret": "test-rtdn-secret"})
    return client.post("/api/v1/billing/google/rtdn", json=envelope, **kwargs)


def _configure_google(monkeypatch):
    monkeypatch.setenv(
        "GOOGLE_PLAY_SERVICE_ACCOUNT_JSON",
        json.dumps({"client_email": "x@example.com",
                    "private_key": "dummy"}),
    )
    monkeypatch.setenv("GOOGLE_PLAY_PACKAGE_NAME", "com.example.penpal")


def _mock_google_ref(monkeypatch, holder):
    """Fetch mock whose payload the test swaps between RTDN calls
    (holder["payload"]) to simulate authoritative state changes."""
    monkeypatch.setattr(
        billing, "_google_fetch_subscription",
        lambda token: holder["payload"],
    )
    monkeypatch.setattr(
        billing, "_google_acknowledge", lambda token, product: None,
    )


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
    # The old set_device_plan grant path is gone, and so is the
    # standalone cache sync that took a precomputed plan: the cache
    # is now written only inside the subscription write transaction,
    # via a resolver that must be app.billing's own tier derivation.
    assert not hasattr(database, "set_device_plan")
    assert not hasattr(database, "_sync_device_plan_from_subscription")
    tok, device_id = _registered("billing-g8@example.com")

    def foreign_resolver(rows):
        return "premium"

    with pytest.raises(PermissionError):
        database.upsert_subscription(
            device_id=device_id, platform="google",
            product_id="penpal_premium_monthly", tier="premium",
            purchase_token_hash="foreign-resolver-token",
            original_transaction_id=None, status="active",
            expires_at=_future(30).isoformat(), auto_renew=True,
            plan_resolver=foreign_resolver)
    # Refused inside the transaction: nothing was written at all.
    assert database.list_subscriptions(device_id) == []
    assert database.get_device(device_id)["plan"] == "free"
    assert _entitlement(tok)["tier"] == "free"


# ---------- Google RTDN ----------

def test_rtdn_cancel_keeps_paid_period_then_refund_ends_it(monkeypatch):
    tok, device_id = _registered("billing-r1@example.com")
    holder = {"payload": _google_payload("penpal_member_monthly")}
    _mock_google_ref(monkeypatch, holder)
    assert _verify_google(
        tok, "rtdn-token-r1", "penpal_member_monthly").status_code == 200
    _configure_google(monkeypatch)

    # SUBSCRIPTION_CANCELED: authoritative state is canceled —
    # auto-renew off, tier kept until expiry.
    holder["payload"] = _google_payload(
        "penpal_member_monthly",
        state="SUBSCRIPTION_STATE_CANCELED", auto_renew=False,
    )
    r = _rtdn({"subscriptionNotification": {
        "notificationType": 3, "purchaseToken": "rtdn-token-r1",
        "subscriptionId": "penpal_member_monthly",
    }})
    assert r.status_code == 200, r.text
    ent = _entitlement(tok)
    assert ent["status"] == "canceled"
    assert ent["auto_renew"] is False
    assert ent["tier"] == "member"

    # SUBSCRIPTION_REVOKED (refund): authoritative state confirms
    # the purchase ended, entitlement ends immediately.
    holder["payload"] = _google_payload(
        "penpal_member_monthly",
        state="SUBSCRIPTION_STATE_EXPIRED",
        expires=_future(-1), auto_renew=False,
    )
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
    holder = {"payload": _google_payload("penpal_member_monthly")}
    _mock_google_ref(monkeypatch, holder)
    assert _verify_google(
        tok, "rtdn-token-r2", "penpal_member_monthly").status_code == 200
    _configure_google(monkeypatch)
    holder["payload"] = _google_payload(
        "penpal_member_monthly",
        state="SUBSCRIPTION_STATE_EXPIRED",
        expires=_future(-1), auto_renew=False,
    )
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
    note = {"testNotification": {"version": "1.0"}}
    # Unconfigured secret: fail-closed 503, never an open endpoint.
    monkeypatch.delenv("GOOGLE_PLAY_RTDN_SECRET", raising=False)
    r = _rtdn(note, headers={})
    assert r.status_code == 503
    assert r.json()["code"] == "billing_not_configured"
    monkeypatch.setenv("GOOGLE_PLAY_RTDN_SECRET", "rtdn-secret")
    assert _rtdn(note, headers={}).status_code == 401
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
        "environment": "Production",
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

    def cert(subject, issuer_name, public_key, issuer_key, oid=None,
             ca=False):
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
            .add_extension(
                x509.BasicConstraints(ca=ca, path_length=1 if ca else None),
                critical=True,
            )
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
                root_key.public_key(), root_key, ca=True)
    inter = cert("Test WWDR", "Test Root CA", inter_key.public_key(),
                 root_key, oid=billing._APPLE_INTERMEDIATE_OID, ca=True)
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
        "signedDate": int(datetime.now(timezone.utc).timestamp() * 1000),
        "data": {
            "bundleId": "com.example.penpal",
            "environment": "Production",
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
    monkeypatch.setenv("APPLE_BUNDLE_ID", "com.example.penpal")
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
    # Anonymous devices may no longer verify purchases (see
    # test_anonymous_cannot_verify), but a subscription row that
    # already exists on an anonymous device (legacy) still follows
    # the user when they register an email account.
    r = client.post("/api/v1/auth/device",
                    json={"device_id": "billing-anon-merge-1"})
    assert r.status_code == 200, r.text
    database.upsert_subscription(
        device_id="billing-anon-merge-1", platform="google",
        product_id="penpal_member_monthly", tier="member",
        purchase_token_hash=hashlib.sha256(b"merge-token-1").hexdigest(),
        original_transaction_id=None, status="active",
        expires_at=_future().isoformat(), auto_renew=True,
    )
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
        "notificationUUID": "00000000-0000-0000-0000-000000000005",
        "version": "2.0",
        "signedDate": int(datetime.now(timezone.utc).timestamp() * 1000),
        "data": {
            "bundleId": "com.example.penpal",
            "environment": "Production",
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


# ---------- security hardening regressions ----------

def test_rtdn_forged_voided_does_not_revoke(monkeypatch):
    tok, _device_id = _registered("billing-sec-r1@example.com")
    holder = {"payload": _google_payload("penpal_member_monthly")}
    _mock_google_ref(monkeypatch, holder)
    assert _verify_google(
        tok, "sec-token-r1", "penpal_member_monthly").status_code == 200
    _configure_google(monkeypatch)
    voided = {"voidedPurchaseNotification": {
        "purchaseToken": "sec-token-r1", "productId": "penpal_member_monthly",
        "refundType": 1,
    }}
    # No secret presented: rejected, entitlement untouched.
    assert _rtdn(voided, headers={}).status_code == 401
    assert _entitlement(tok)["tier"] == "member"
    # Secret presented but Google still reports the purchase active:
    # the forged voided notice alone must not strip entitlement.
    r = _rtdn(voided)
    assert r.status_code == 200, r.text
    ent = _entitlement(tok)
    assert ent["status"] == "active"
    assert ent["tier"] == "member"
    # Genuine void: authoritative state has ended -> refunded.
    holder["payload"] = _google_payload(
        "penpal_member_monthly", state="SUBSCRIPTION_STATE_EXPIRED",
        expires=_future(-1), auto_renew=False,
    )
    r = _rtdn(voided)
    assert r.status_code == 200, r.text
    assert _entitlement(tok)["status"] == "refunded"
    assert _entitlement(tok)["tier"] == "free"


def test_rtdn_refetch_failure_is_5xx_and_keeps_state(monkeypatch):
    tok, _device_id = _registered("billing-sec-r2@example.com")
    _mock_google(monkeypatch, _google_payload("penpal_member_monthly"))
    assert _verify_google(
        tok, "sec-token-r2", "penpal_member_monthly").status_code == 200
    note = {"subscriptionNotification": {
        "notificationType": 13, "purchaseToken": "sec-token-r2",
        "subscriptionId": "penpal_member_monthly",
    }}
    # Google credentials unconfigured: 503 for Pub/Sub retry, and
    # the notification type mapping is NOT applied as a fallback.
    r = _rtdn(note)
    assert r.status_code == 503
    assert r.json()["code"] == "billing_not_configured"
    assert _entitlement(tok)["status"] == "active"
    # Authoritative re-fetch failing (upstream or not-found): 5xx,
    # state untouched, never fall through to the notification body.
    _configure_google(monkeypatch)
    for status, code in ((502, "billing_upstream_error"),
                         (400, "billing_purchase_not_found")):
        def _fail(token, _s=status, _c=code):
            raise billing.ApiError(_s, _c, "boom")
        monkeypatch.setattr(billing, "_google_fetch_subscription", _fail)
        r = _rtdn(note)
        assert r.status_code >= 500, r.text
        assert _entitlement(tok)["status"] == "active"
        assert _entitlement(tok)["tier"] == "member"


def test_google_test_purchase_rejected_in_production(monkeypatch):
    tok, device_id = _registered("billing-sec-g1@example.com")
    _mock_google(monkeypatch, _google_payload(
        "penpal_member_monthly", test_purchase=True))
    r = _verify_google(tok, "test-token-1", "penpal_member_monthly")
    assert r.status_code == 403
    assert r.json()["code"] == "billing_test_purchase_forbidden"
    assert database.list_subscriptions(device_id) == []
    assert _entitlement(tok)["tier"] == "free"
    # Explicit sandbox configuration allows license-tester purchases.
    monkeypatch.setenv("BILLING_ENVIRONMENT", "sandbox")
    r = _verify_google(tok, "test-token-1", "penpal_member_monthly")
    assert r.status_code == 200, r.text
    assert _entitlement(tok)["tier"] == "member"


def test_anonymous_cannot_verify(monkeypatch):
    r = client.post("/api/v1/auth/device",
                    json={"device_id": "billing-anon-verify-1"})
    assert r.status_code == 200, r.text
    anon_tok = r.json()["token"]
    _mock_google(monkeypatch, _google_payload("penpal_member_monthly"))
    r = _verify_google(anon_tok, "anon-token-1", "penpal_member_monthly")
    assert r.status_code == 403
    assert r.json()["code"] == "billing_registration_required"
    monkeypatch.setenv("APPLE_BUNDLE_ID", "com.example.penpal")
    r = client.post(
        "/api/v1/billing/apple/verify",
        json={"transaction_id": "2000000000000099"},
        headers=_auth(anon_tok),
    )
    assert r.status_code == 403
    assert r.json()["code"] == "billing_registration_required"
    assert database.list_subscriptions("billing-anon-verify-1") == []


def _custom_chain(*, leaf_key=None, inter_key=None, leaf_ca=False,
                  inter_ca=True, inter_issuer="Test Root CA"):
    """Apple-shaped chain with caller-chosen key types / CA flags,
    for hostile-x5c tests. Returns (root_pem, leaf, inter, leaf_key)
    where leaf_key is the EC key that signs the JWS (may differ
    from the leaf certificate's key)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    def cert(subject, issuer_name, public_key, issuer_key, oid, ca):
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
            .add_extension(
                x509.BasicConstraints(ca=ca, path_length=1 if ca else None),
                critical=True,
            )
        )
        if oid:
            builder = builder.add_extension(
                x509.UnrecognizedExtension(
                    x509.ObjectIdentifier(oid), b"\x05\x00"),
                critical=False,
            )
        # Ed25519/Ed448 sign without a hash algorithm.
        from cryptography.hazmat.primitives.asymmetric import (
            ed448, ed25519,
        )
        if isinstance(issuer_key, (ed25519.Ed25519PrivateKey,
                                   ed448.Ed448PrivateKey)):
            return builder.sign(issuer_key, None)
        return builder.sign(issuer_key, hashes.SHA256())

    root_key = ec.generate_private_key(ec.SECP256R1())
    inter_key = inter_key or ec.generate_private_key(ec.SECP256R1())
    sign_key = ec.generate_private_key(ec.SECP256R1())
    leaf_key = leaf_key or sign_key
    root = cert("Test Root CA", "Test Root CA", root_key.public_key(),
                root_key, None, True)
    inter = cert("Test WWDR", inter_issuer, inter_key.public_key(),
                 root_key, billing._APPLE_INTERMEDIATE_OID, inter_ca)
    leaf = cert("Test Leaf", "Test WWDR", leaf_key.public_key(),
                inter_key, billing._APPLE_LEAF_OID, leaf_ca)
    root_pem = root.public_bytes(serialization.Encoding.PEM).decode()
    return root_pem, leaf, inter, sign_key


def _post_apple_notification(signed):
    return client.post(
        "/api/v1/billing/apple/notifications",
        json={"signedPayload": signed},
    )


def test_apple_jws_hostile_key_types_never_500(monkeypatch):
    from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

    monkeypatch.setenv("APPLE_BUNDLE_ID", "com.example.penpal")
    payload = {"notificationType": "TEST", "version": "2.0"}

    # RSA intermediate (validly signed chain): verifies cleanly.
    root_pem, leaf, inter, sign_key = _custom_chain(
        inter_key=rsa.generate_private_key(
            public_exponent=65537, key_size=2048),
    )
    monkeypatch.setenv("APPLE_ROOT_CA_PEM", root_pem)
    r = _post_apple_notification(
        _sign_apple_jws(payload, leaf, inter, sign_key))
    assert r.status_code == 200, r.text

    # Ed25519 intermediate: no signature_hash_algorithm — must not
    # 500 (valid chain verifies, or at worst a clean 401).
    root_pem, leaf, inter, sign_key = _custom_chain(
        inter_key=ed25519.Ed25519PrivateKey.generate(),
    )
    monkeypatch.setenv("APPLE_ROOT_CA_PEM", root_pem)
    r = _post_apple_notification(
        _sign_apple_jws(payload, leaf, inter, sign_key))
    assert r.status_code in (200, 401), r.text

    # Ed25519 leaf certificate: ES256 JWS cannot verify against it.
    root_pem, leaf, inter, sign_key = _custom_chain(
        leaf_key=ed25519.Ed25519PrivateKey.generate(),
    )
    monkeypatch.setenv("APPLE_ROOT_CA_PEM", root_pem)
    r = _post_apple_notification(
        _sign_apple_jws(payload, leaf, inter, sign_key))
    assert r.status_code == 401
    assert r.json()["code"] == "billing_invalid_signature"

    # RSA leaf certificate likewise.
    root_pem, leaf, inter, sign_key = _custom_chain(
        leaf_key=rsa.generate_private_key(
            public_exponent=65537, key_size=2048),
    )
    monkeypatch.setenv("APPLE_ROOT_CA_PEM", root_pem)
    r = _post_apple_notification(
        _sign_apple_jws(payload, leaf, inter, sign_key))
    assert r.status_code == 401


def test_apple_jws_chain_shape_enforced(monkeypatch):
    from cryptography.hazmat.primitives import serialization

    monkeypatch.setenv("APPLE_BUNDLE_ID", "com.example.penpal")
    payload = {"notificationType": "TEST", "version": "2.0"}

    # Single-leaf chain: WWDR intermediate is mandatory.
    root_pem, leaf, inter, sign_key = _custom_chain()
    monkeypatch.setenv("APPLE_ROOT_CA_PEM", root_pem)
    signed = _sign_apple_jws(payload, leaf, inter, sign_key)
    header = json.loads(base64.urlsafe_b64decode(
        signed.split(".")[0] + "=="))
    header["x5c"] = [base64.b64encode(
        leaf.public_bytes(serialization.Encoding.DER)).decode()]
    head = base64.urlsafe_b64encode(
        json.dumps(header).encode()).decode().rstrip("=")
    r = _post_apple_notification(
        f"{head}.{signed.split('.')[1]}.{signed.split('.')[2]}")
    assert r.status_code == 401
    assert r.json()["code"] == "billing_invalid_signature"

    # Leaf claiming CA, intermediate without CA, broken
    # issuer/subject linkage: all 401.
    for kwargs in ({"leaf_ca": True}, {"inter_ca": False},
                   {"inter_issuer": "Some Other CA"}):
        root_pem, leaf, inter, sign_key = _custom_chain(**kwargs)
        monkeypatch.setenv("APPLE_ROOT_CA_PEM", root_pem)
        r = _post_apple_notification(
            _sign_apple_jws(payload, leaf, inter, sign_key))
        assert r.status_code == 401, (kwargs, r.text)
        assert r.json()["code"] == "billing_invalid_signature"


def _apple_notification_payload(txn, leaf, inter, leaf_key, *,
                                notification_type="DID_RENEW",
                                uuid="00000000-0000-0000-0000-0000000000aa",
                                signed_date=None, data_bundle="com.example.penpal",
                                data_env="Production", subtype=None):
    payload = {
        "notificationType": notification_type,
        "notificationUUID": uuid,
        "version": "2.0",
        "signedDate": signed_date if signed_date is not None else int(
            datetime.now(timezone.utc).timestamp() * 1000),
        "data": {
            "bundleId": data_bundle,
            "environment": data_env,
            "signedTransactionInfo": _sign_apple_jws(
                txn, leaf, inter, leaf_key),
            "signedRenewalInfo": _sign_apple_jws(
                {"autoRenewStatus": 1}, leaf, inter, leaf_key),
        },
    }
    if subtype:
        payload["subtype"] = subtype
    return _sign_apple_jws(payload, leaf, inter, leaf_key)


def _seed_apple_sub(monkeypatch, email, original_id):
    tok, device_id = _registered(email)
    root_pem, leaf, inter, leaf_key = _make_apple_chain()
    monkeypatch.setenv("APPLE_BUNDLE_ID", "com.example.penpal")
    monkeypatch.setenv("APPLE_ROOT_CA_PEM", root_pem)
    monkeypatch.setattr(
        billing, "_apple_fetch_transaction",
        lambda txn_id: {
            "transaction": _apple_txn(original_id=original_id),
            "status": 1, "auto_renew": True,
        },
    )
    r = client.post(
        "/api/v1/billing/apple/verify",
        json={"transaction_id": "2000000000000001"}, headers=_auth(tok),
    )
    assert r.status_code == 200, r.text
    return tok, device_id, leaf, inter, leaf_key


def test_apple_bundle_id_enforced(monkeypatch):
    tok, device_id, leaf, inter, leaf_key = _seed_apple_sub(
        monkeypatch, "billing-sec-a1@example.com", "1000000000000011")
    txn = _apple_txn(original_id="1000000000000011")
    # data.bundleId missing/empty/wrong: never passes.
    for bad in (None, "", "com.evil.app"):
        signed = _apple_notification_payload(
            txn, leaf, inter, leaf_key, data_bundle=bad)
        r = _post_apple_notification(signed)
        assert r.status_code == 403, (bad, r.text)
        assert r.json()["code"] == "billing_account_mismatch"
    # Inner transaction bundleId wrong/empty: never passes.
    for bad in ("", "com.evil.app"):
        signed = _apple_notification_payload(
            _apple_txn(original_id="1000000000000011", bundleId=bad),
            leaf, inter, leaf_key)
        r = _post_apple_notification(signed)
        assert r.status_code == 403, (bad, r.text)
    # Bundle unconfigured: 503 on notification and verify alike.
    monkeypatch.delenv("APPLE_BUNDLE_ID", raising=False)
    signed = _apple_notification_payload(txn, leaf, inter, leaf_key)
    r = _post_apple_notification(signed)
    assert r.status_code == 503
    assert r.json()["code"] == "billing_not_configured"
    r = client.post(
        "/api/v1/billing/apple/verify",
        json={"jws": _sign_apple_jws(txn, leaf, inter, leaf_key)},
        headers=_auth(tok),
    )
    assert r.status_code == 503
    assert _entitlement(tok)["tier"] == "premium"  # unchanged


def test_apple_sandbox_rejected_in_production(monkeypatch):
    tok, device_id = _registered("billing-sec-a2@example.com")
    root_pem, leaf, inter, leaf_key = _make_apple_chain()
    monkeypatch.setenv("APPLE_BUNDLE_ID", "com.example.penpal")
    monkeypatch.setenv("APPLE_ROOT_CA_PEM", root_pem)
    sandbox_txn = _apple_txn(
        "penpal_member_monthly", original_id="1000000000000012",
        environment="Sandbox",
    )
    # Client JWS verify: Sandbox under production config refused,
    # and no subscription row is written.
    r = client.post(
        "/api/v1/billing/apple/verify",
        json={"jws": _sign_apple_jws(sandbox_txn, leaf, inter, leaf_key)},
        headers=_auth(tok),
    )
    assert r.status_code == 403
    assert r.json()["code"] == "billing_environment_mismatch"
    assert database.list_subscriptions(device_id) == []
    # Missing environment is refused too.
    no_env = _apple_txn("penpal_member_monthly",
                        original_id="1000000000000012")
    del no_env["environment"]
    r = client.post(
        "/api/v1/billing/apple/verify",
        json={"jws": _sign_apple_jws(no_env, leaf, inter, leaf_key)},
        headers=_auth(tok),
    )
    assert r.status_code == 403
    assert database.list_subscriptions(device_id) == []
    # Explicit sandbox config accepts the same Sandbox transaction.
    monkeypatch.setenv("BILLING_ENVIRONMENT", "sandbox")
    r = client.post(
        "/api/v1/billing/apple/verify",
        json={"jws": _sign_apple_jws(sandbox_txn, leaf, inter, leaf_key)},
        headers=_auth(tok),
    )
    assert r.status_code == 200, r.text
    assert _entitlement(tok)["tier"] == "member"
    monkeypatch.delenv("BILLING_ENVIRONMENT", raising=False)

    # Notification: data.environment Sandbox under production
    # config refused; inner-transaction Sandbox likewise.
    tok2, _d2, leaf, inter, leaf_key = _seed_apple_sub(
        monkeypatch, "billing-sec-a3@example.com", "1000000000000013")
    prod_txn = _apple_txn(original_id="1000000000000013")
    signed = _apple_notification_payload(
        prod_txn, leaf, inter, leaf_key,
        notification_type="EXPIRED", data_env="Sandbox")
    r = _post_apple_notification(signed)
    assert r.status_code == 403
    assert r.json()["code"] == "billing_environment_mismatch"
    assert _entitlement(tok2)["status"] == "active"
    signed = _apple_notification_payload(
        _apple_txn(original_id="1000000000000013",
                   environment="Sandbox"),
        leaf, inter, leaf_key, notification_type="EXPIRED")
    r = _post_apple_notification(signed)
    assert r.status_code == 403
    assert _entitlement(tok2)["status"] == "active"
    assert _entitlement(tok2)["tier"] == "premium"


def test_apple_notification_idempotent_and_ordered(monkeypatch):
    tok, device_id, leaf, inter, leaf_key = _seed_apple_sub(
        monkeypatch, "billing-sec-a4@example.com", "1000000000000014")
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    renewed_txn = _apple_txn(
        original_id="1000000000000014", expires=_future(60))
    # DID_RENEW at T+2000 applies.
    signed = _apple_notification_payload(
        renewed_txn, leaf, inter, leaf_key,
        notification_type="DID_RENEW",
        uuid="00000000-0000-0000-0000-0000000000b1",
        signed_date=now_ms + 2000)
    r = _post_apple_notification(signed)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "active"
    expires_after_renew = _entitlement(tok)["expires_at"]
    # Exact redelivery: duplicate UUID acknowledged, not re-applied.
    r = _post_apple_notification(signed)
    assert r.status_code == 200, r.text
    assert r.json()["ignored"] == "duplicate_notification"
    # Out-of-order older EXPIRED must not overwrite the renewal.
    signed_old = _apple_notification_payload(
        _apple_txn(original_id="1000000000000014", expires=_future(-1)),
        leaf, inter, leaf_key, notification_type="EXPIRED",
        uuid="00000000-0000-0000-0000-0000000000b2",
        signed_date=now_ms + 1000)
    r = _post_apple_notification(signed_old)
    assert r.status_code == 200, r.text
    assert r.json()["ignored"] == "stale_notification"
    ent = _entitlement(tok)
    assert ent["status"] == "active"
    assert ent["tier"] == "premium"
    assert ent["expires_at"] == expires_after_renew
    # A genuinely newer EXPIRED still applies.
    signed_new = _apple_notification_payload(
        _apple_txn(original_id="1000000000000014", expires=_future(-1)),
        leaf, inter, leaf_key, notification_type="EXPIRED",
        uuid="00000000-0000-0000-0000-0000000000b3",
        signed_date=now_ms + 3000)
    r = _post_apple_notification(signed_new)
    assert r.status_code == 200, r.text
    assert _entitlement(tok)["status"] == "expired"
    assert _entitlement(tok)["tier"] == "free"
    sub = database.list_subscriptions(device_id)[0]
    assert sub["last_notification_uuid"] == \
        "00000000-0000-0000-0000-0000000000b3"
    assert sub["last_notification_signed_date"] == now_ms + 3000


def test_apple_notification_same_signed_date_different_uuid_is_stale(
        monkeypatch):
    """Strictly-greater policy: an equal signedDate never applies,
    even under a different UUID (first writer wins)."""
    tok, device_id, leaf, inter, leaf_key = _seed_apple_sub(
        monkeypatch, "billing-sec-a5@example.com", "1000000000000015")
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    signed = _apple_notification_payload(
        _apple_txn(original_id="1000000000000015", expires=_future(60)),
        leaf, inter, leaf_key, notification_type="DID_RENEW",
        uuid="00000000-0000-0000-0000-0000000000c1",
        signed_date=now_ms + 2000)
    r = _post_apple_notification(signed)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "active"
    # Same signedDate, different UUID, opposite outcome: stale.
    signed_equal = _apple_notification_payload(
        _apple_txn(original_id="1000000000000015", expires=_future(-1)),
        leaf, inter, leaf_key, notification_type="EXPIRED",
        uuid="00000000-0000-0000-0000-0000000000c2",
        signed_date=now_ms + 2000)
    r = _post_apple_notification(signed_equal)
    assert r.status_code == 200, r.text
    assert r.json()["ignored"] == "stale_notification"
    ent = _entitlement(tok)
    assert ent["status"] == "active"
    assert ent["tier"] == "premium"
    sub = database.list_subscriptions(device_id)[0]
    assert sub["last_notification_uuid"] == \
        "00000000-0000-0000-0000-0000000000c1"
    assert sub["last_notification_signed_date"] == now_ms + 2000


def test_apple_notification_cas_semantics(monkeypatch):
    """Direct CAS contract: newer applies, older/equal return None
    and change nothing; expires_at never moves backwards except on
    refund."""
    _tok, device_id, _leaf, _inter, _key = _seed_apple_sub(
        monkeypatch, "billing-sec-a6@example.com", "1000000000000016")
    sub = database.list_subscriptions(device_id)[0]
    far = _future(400).isoformat()  # beyond the seeded +365d expiry
    near = _future(10).isoformat()
    past = _future(-1).isoformat()

    def cas(signed_date, uuid, status, expires_at):
        return database.update_subscription_if_newer_notification(
            sub["id"], signed_date, status=status,
            expires_at=expires_at, auto_renew=status == "active",
            product_id=sub["product_id"], tier=sub["tier"],
            last_notification_uuid=uuid,
            last_notification_signed_date=signed_date)

    # Newer DID_RENEW (signedDate=200) applies first.
    updated = cas(200, "uuid-renew", "active", far)
    assert updated["status"] == "active"
    assert updated["expires_at"] == far
    # Older EXPIRED (signedDate=100) must not roll it back.
    assert cas(100, "uuid-expired-old", "expired", past) is None
    # Equal signedDate, different UUID: stale, first writer wins.
    assert cas(200, "uuid-expired-equal", "expired", past) is None
    row = database.list_subscriptions(device_id)[0]
    assert row["status"] == "active"
    assert row["expires_at"] == far
    assert row["last_notification_uuid"] == "uuid-renew"
    assert row["last_notification_signed_date"] == 200
    # Newer signedDate but earlier expires_at: status applies,
    # expiry is monotonic and stays at the later date.
    updated = cas(300, "uuid-renew-2", "active", near)
    assert updated["status"] == "active"
    assert updated["expires_at"] == far
    # Refund is exempt from the monotonic guard.
    updated = cas(400, "uuid-refund", "refunded", past)
    assert updated["status"] == "refunded"
    assert updated["expires_at"] == past


def test_apple_notifications_concurrent_newer_wins(monkeypatch):
    """Two notifications in flight at once (Barrier-synchronised
    threads calling the handler entry): a DID_RENEW signed at T+2000
    and an EXPIRED signed at T+1000. Whichever lands first, the final
    state must be the renewal — the older EXPIRED can never
    overwrite it. A concurrent exact redelivery likewise applies
    exactly once."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    for round_no in range(3):
        original_id = f"100000000000010{round_no}"
        tok, device_id, leaf, inter, leaf_key = _seed_apple_sub(
            monkeypatch, f"billing-sec-a7-{round_no}@example.com",
            original_id)
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        renew_uuid = f"00000000-0000-0000-0000-0000000000d{round_no}"
        signed_renew = _apple_notification_payload(
            _apple_txn(original_id=original_id, expires=_future(60)),
            leaf, inter, leaf_key, notification_type="DID_RENEW",
            uuid=renew_uuid, signed_date=now_ms + 2000)
        signed_expired = _apple_notification_payload(
            _apple_txn(original_id=original_id, expires=_future(-1)),
            leaf, inter, leaf_key, notification_type="EXPIRED",
            uuid=f"00000000-0000-0000-0000-0000000000e{round_no}",
            signed_date=now_ms + 1000)
        barrier = threading.Barrier(2)

        def deliver(signed):
            barrier.wait(timeout=10)
            return billing.apple_notifications(
                billing.AppleNotificationIn(signedPayload=signed))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                deliver, [signed_renew, signed_expired]))
        # Renewal always applies; expiry either landed first (then
        # was overwritten) or was rejected as stale.
        assert results[0] == {"ok": True, "status": "active"}, results
        assert results[1] in (
            {"ok": True, "status": "expired"},
            {"ok": True, "ignored": "stale_notification"},
        ), results
        ent = _entitlement(tok)
        assert ent["status"] == "active"
        assert ent["tier"] == "premium"
        # The devices.plan CACHE must agree too — not just the
        # subscription record (A9 cache race).
        assert database.get_device(device_id)["plan"] == "premium"
        sub = database.list_subscriptions(device_id)[0]
        assert sub["last_notification_uuid"] == renew_uuid
        assert sub["last_notification_signed_date"] == now_ms + 2000

        # Concurrent exact redelivery of a newer notification:
        # exactly one applies, the other is the duplicate.
        signed_newer = _apple_notification_payload(
            _apple_txn(original_id=original_id, expires=_future(90)),
            leaf, inter, leaf_key, notification_type="DID_RENEW",
            uuid=f"00000000-0000-0000-0000-0000000000f{round_no}",
            signed_date=now_ms + 3000)
        barrier = threading.Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                deliver, [signed_newer, signed_newer]))
        assert sorted(
            r.get("status") or r.get("ignored") for r in results
        ) == ["active", "duplicate_notification"], results


def test_plan_cache_sync_is_inside_cas_transaction(monkeypatch):
    """Controlled interleave of the A9 cache race: the EXPIRED
    notification's CAS has applied and it is about to sync the plan
    cache (tier would be free) when the newer DID_RENEW arrives.
    Because cache recompute+write happen inside the CAS transaction,
    the renewal cannot slip in between and then be overwritten by
    the older thread's stale free — it waits for the transaction,
    applies after, and the final cache is premium."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    tok, device_id, leaf, inter, leaf_key = _seed_apple_sub(
        monkeypatch, "billing-sec-a8@example.com", "1000000000000017")
    assert database.get_device(device_id)["plan"] == "premium"
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    signed_expired = _apple_notification_payload(
        _apple_txn(original_id="1000000000000017", expires=_future(-1)),
        leaf, inter, leaf_key, notification_type="EXPIRED",
        uuid="00000000-0000-0000-0000-0000000000a8",
        signed_date=now_ms + 1000)
    signed_renew = _apple_notification_payload(
        _apple_txn(original_id="1000000000000017", expires=_future(60)),
        leaf, inter, leaf_key, notification_type="DID_RENEW",
        uuid="00000000-0000-0000-0000-0000000000a9",
        signed_date=now_ms + 2000)

    real_sync = database._sync_plan_cache_in_txn
    expired_inside_txn = threading.Event()
    release_expired = threading.Event()
    first = {"done": False}

    def pausing_sync(conn, dev_id, resolver):
        # Pause only the first (EXPIRED) sync, mid-transaction,
        # after its CAS UPDATE has landed.
        if not first["done"]:
            first["done"] = True
            expired_inside_txn.set()
            assert release_expired.wait(timeout=10)
        return real_sync(conn, dev_id, resolver)

    monkeypatch.setattr(
        database, "_sync_plan_cache_in_txn", pausing_sync)

    def deliver(signed):
        return billing.apple_notifications(
            billing.AppleNotificationIn(signedPayload=signed))

    with ThreadPoolExecutor(max_workers=2) as pool:
        expired_future = pool.submit(deliver, signed_expired)
        assert expired_inside_txn.wait(timeout=10)
        renew_future = pool.submit(deliver, signed_renew)
        # The renewal must be blocked behind the EXPIRED
        # transaction's write lock, not interleaving with it.
        with pytest.raises(Exception):
            renew_future.result(timeout=0.5)
        release_expired.set()
        assert expired_future.result(timeout=10) == {
            "ok": True, "status": "expired"}
        assert renew_future.result(timeout=10) == {
            "ok": True, "status": "active"}

    ent = _entitlement(tok)
    assert ent["tier"] == "premium"
    assert ent["status"] == "active"
    assert database.get_device(device_id)["plan"] == "premium"


def test_plan_cache_consistent_under_concurrent_upserts(monkeypatch):
    """Same race class on the verify/RTDN path (_apply_subscription
    -> upsert): concurrent writes alternating entitled/expired must
    never leave devices.plan disagreeing with the final subscription
    state, whichever write lands last."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    _tok, device_id = _registered("billing-sec-a9@example.com")
    barrier = threading.Barrier(2)

    def apply(status, expires):
        barrier.wait(timeout=10)
        for _ in range(10):
            billing._apply_subscription(
                device_id, platform="google",
                product_id="penpal_premium_monthly", tier="premium",
                purchase_token_hash="cache-race-token",
                original_transaction_id=None, status=status,
                expires_at=expires, auto_renew=status == "active")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(apply, "active", _future(30).isoformat()),
            pool.submit(apply, "expired", _future(-1).isoformat()),
        ]
        for f in futures:
            f.result(timeout=30)
    assert database.get_device(device_id)["plan"] == \
        billing.current_tier(device_id)
