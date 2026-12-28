"""Play batch B tests — public privacy/delete pages + real deletion.

Deletion must hard-delete the account and every row keyed by its
device_id/email (letters, memories, persona, eligibility/lineage,
subscriptions, codes, logs) in one transaction, leave other users
untouched, and keep only the disclosed non-content records
(admin_audit_log, aggregates).
"""
import os
import re
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="penpal-delete-test-")
os.environ["JWT_SECRET"] = "test-secret"
for k in ("DASHSCOPE_API_KEY", "HUNYUAN_API_KEY", "SILICONFLOW_API_KEY",
          "ZHIPU_API_KEY", "GENERIC_LLM_API_KEY"):
    os.environ.pop(k, None)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import account_deletion, database, eligibility, email_auth  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()
client = TestClient(app)
CHAR = database.list_characters()[0]["id"]
CODE_RE = re.compile(r"(\d{6})")


def _register(email: str, password: str = "password123"):
    token, code, _png = email_auth.create_captcha()
    r = client.post("/api/v1/auth/register", json={
        "email": email, "password": password,
        "birth_date": "1996-06-15", "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
    })
    assert r.status_code == 200, r.text
    return r.json()


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _seed_account_data(device_id: str, email: str) -> dict:
    """One row in (almost) every user-keyed table."""
    database.start_relationship(device_id, CHAR, 3)
    letter = database.create_user_letter(
        device_id, CHAR, "这是一封要被删除的信", "2026-12-23T00:00:00+00:00", True)
    reply = database.create_reply_letter(device_id, CHAR, "回信也要删")
    memory = database.create_memory(
        device_id, CHAR, "note", "阳台种薄荷",
        source_letter_ids=[letter["id"]], subject_label="薄荷")
    database.get_persona(device_id, CHAR)
    database.update_persona(device_id, CHAR, {"summary": "喜欢薄荷的人"})
    eligibility.evaluate_letter(letter)
    eligibility.add_lineage_edge(memory["id"], "memory", letter["id"], "letter")
    database.award_point(device_id, "write", ref_id=str(letter["id"]))
    database.grant_unlock(device_id, CHAR, "points")
    now = "2026-12-22T00:00:00+00:00"
    with database.connect() as conn:
        conn.execute(
            "INSERT INTO enclosed_photos (device_id, character_id, photo_id,"
            " letter_id, created_at) VALUES (?, ?, 'life1', ?, ?)",
            (device_id, CHAR, reply["id"], now))
        conn.execute(
            "INSERT INTO memory_settings (device_id, character_id,"
            " disabled_all, updated_at) VALUES (?, ?, 0, ?)",
            (device_id, CHAR, now))
        conn.execute(
            "INSERT INTO consolidation_runs (device_id, character_id,"
            " last_run_at) VALUES (?, ?, ?)", (device_id, CHAR, now))
        conn.execute(
            "INSERT INTO consolidation_pending (job_id, idempotency_key,"
            " device_id, character_id, source_letter_ids, extractor_version,"
            " prompt_version, schema_version, result_hash, error_reason,"
            " created_at, updated_at) VALUES ('j1', ?, ?, ?, ?, 'e', 'p',"
            " 's', 'h', 'bad', ?, ?)",
            (f"pending-{device_id}", device_id, CHAR,
             f"[{letter['id']}]", now, now))
        conn.execute(
            "INSERT INTO consolidation_applied (idempotency_key, job_id,"
            " device_id, character_id, source_letter_ids,"
            " extractor_version, prompt_version, schema_version,"
            " result_hash, memories_added, created_at)"
            " VALUES (?, 'j2', ?, ?, ?, 'e', 'p', 's', 'h', 1, ?)",
            (f"applied-{device_id}", device_id, CHAR,
             f"[{letter['id']}]", now))
        conn.execute(
            "INSERT INTO subscriptions (device_id, platform, product_id,"
            " tier, purchase_token_hash, status, created_at, updated_at)"
            " VALUES (?, 'google', 'member_monthly', 'member', ?,"
            " 'active', ?, ?)", (device_id, f"hash-{device_id}", now, now))
        conn.execute(
            "INSERT INTO entitlement_state (device_id, archive_tickets,"
            " ticket_anchor_at, expedite_month, expedite_used,"
            " updated_at) VALUES (?, 1, ?, '2026-12', 1, ?)",
            (device_id, now, now))
        conn.execute(
            "INSERT INTO referrals (inviter_device_id, referred_device_id,"
            " successful, created_at) VALUES (?, ?, 1, ?)",
            (device_id, f"referred-{device_id}", now))
        conn.execute(
            "INSERT INTO device_merges (source_device_id, target_device_id,"
            " created_at) VALUES ('anon-old', ?, ?)", (device_id, now))
        # Batch 2 memory child tables (composite FKs): usage,
        # correction, control event, anchor — revisions, sources
        # and subjects already exist via create_memory above.
        rev = conn.execute(
            "SELECT current_revision_id FROM memories WHERE id = ?",
            (memory["id"],)).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO correction_log (device_id, character_id,"
            " target_memory_id, new_revision_id, trigger_letter_ids,"
            " correction_type, result, created_at)"
            " VALUES (?, ?, ?, ?, ?, 'fact', 'applied', ?)",
            (device_id, CHAR, memory["id"], rev,
             f"[{letter['id']}]", now))
        conn.execute(
            "INSERT INTO memory_usage (letter_id, memory_id,"
            " device_id, character_id, revision_id, injected_at,"
            " correction_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (letter["id"], memory["id"], device_id, CHAR, rev, now,
             cur.lastrowid))
        conn.execute(
            "INSERT INTO memory_control_events (memory_id,"
            " device_id, character_id, action, recorded_at)"
            " VALUES (?, ?, ?, 'disable', ?)",
            (memory["id"], device_id, CHAR, now))
        conn.execute(
            "INSERT OR REPLACE INTO memory_anchor (memory_id, device_id,"
            " character_id, anchor, updated_at)"
            " VALUES (?, ?, ?, 1, ?)",
            (memory["id"], device_id, CHAR, now))
        conn.execute(
            "INSERT INTO admin_audit_log (created_at, operator, action,"
            " letter_id, reason, result) VALUES (?, 'admin', 'view', ?,"
            " '执法检查', 'ok')", (now, letter["id"]))
    database.create_verification_code(email, "verify", "0" * 64,
                                      "2999-01-01T00:00:00+00:00")
    return {"letter_id": letter["id"], "reply_id": reply["id"],
            "memory_id": memory["id"]}


def _rows(table: str, where: str, params: tuple) -> int:
    with database.connect() as conn:
        return conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {where}", params
        ).fetchone()[0]


def _assert_account_gone(device_id: str, email: str, seeded: dict):
    assert database.get_user_by_email(email) is None
    assert database.get_device(device_id) is None
    for table in account_deletion._DEVICE_TABLES:
        assert _rows(table, "device_id = ?", (device_id,)) == 0, table
    for table in account_deletion._MEMORY_CHILD_TABLES + (
            "memory_revisions", "memory_subjects"):
        assert _rows(table, "device_id = ?", (device_id,)) == 0, table
    with database.connect() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    for table in account_deletion._EMAIL_TABLES:
        assert _rows(table, "email = ?", (email,)) == 0, table
    assert _rows("login_attempts", "account = ?", (email,)) == 0
    assert _rows("referrals",
                 "inviter_device_id = ? OR referred_device_id = ?",
                 (device_id, device_id)) == 0
    assert _rows("device_merges",
                 "source_device_id = ? OR target_device_id = ?",
                 (device_id, device_id)) == 0
    assert _rows("content_eligibility",
                 "source_id = ? AND source_type = 'letter'",
                 (str(seeded["letter_id"]),)) == 0
    assert _rows("content_lineage",
                 "source_id = ? OR derived_id = ?",
                 (str(seeded["letter_id"]), str(seeded["memory_id"]))) == 0
    assert _rows("consolidation_applied", "idempotency_key = ?",
                 (f"applied-{device_id}",)) == 0
    # Disclosed retention: audit log keeps letter id + reason only.
    assert _rows("admin_audit_log", "letter_id = ?",
                 (seeded["letter_id"],)) == 1


# ---------- public pages ----------

def test_privacy_page_is_full_public_policy():
    r = client.get("/privacy")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    for needle in ("Slowfriend Privacy Policy", "Developer: Slowfriend",
                   "support@slowfriend.app", "Date of birth",
                   "Device identifier", "SiliconFlow", "Resend",
                   "/delete-account", "deleted from our",
                   "does <strong>not</strong>"):
        assert needle in r.text, needle


def test_delete_account_page_names_app_and_developer():
    r = client.get("/delete-account")
    assert r.status_code == 200
    for needle in ("Delete your Slowfriend account", "Developer: Slowfriend",
                   "support@slowfriend.app", "DELETE",
                   "/api/v1/account-deletion"):
        assert needle in r.text, needle


# ---------- in-app deletion ----------

def test_in_app_delete_requires_confirm_and_password():
    reg = _register("inapp-guard@example.com")
    seeded = _seed_account_data(reg["device_id"], "inapp-guard@example.com")
    r = client.post("/api/v1/auth/delete-account",
                    json={"password": "password123", "confirm": "yes"},
                    headers=_auth(reg["token"]))
    assert r.status_code == 400
    r = client.post("/api/v1/auth/delete-account",
                    json={"password": "wrong-password", "confirm": "DELETE"},
                    headers=_auth(reg["token"]))
    assert r.status_code == 401
    assert r.json()["code"] == "current_password_wrong"
    # Nothing deleted, still signed in.
    assert database.get_user_by_email("inapp-guard@example.com") is not None
    assert _rows("letters", "device_id = ?", (reg["device_id"],)) == 2
    assert seeded["letter_id"]


def test_in_app_delete_hard_deletes_everything():
    other = _register("bystander@example.com")
    other_seeded = _seed_account_data(other["device_id"],
                                      "bystander@example.com")
    reg = _register("inapp-delete@example.com")
    seeded = _seed_account_data(reg["device_id"], "inapp-delete@example.com")
    r = client.post("/api/v1/auth/delete-account",
                    json={"password": "password123", "confirm": "DELETE"},
                    headers=_auth(reg["token"]))
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "deleted": True}
    _assert_account_gone(reg["device_id"], "inapp-delete@example.com", seeded)
    # Token is dead, login is dead.
    r = client.get("/api/v1/auth/me", headers=_auth(reg["token"]))
    assert r.status_code == 401
    r = client.post("/api/v1/auth/login-email", json={
        "email": "inapp-delete@example.com", "password": "password123"})
    assert r.status_code == 401
    # Bystander untouched.
    assert database.get_user_by_email("bystander@example.com") is not None
    assert _rows("letters", "device_id = ?", (other["device_id"],)) == 2
    assert other_seeded["letter_id"]


def test_in_app_delete_anonymous_device_rejected():
    r = client.post("/api/v1/auth/device", json={"device_id": "anon-del-1"})
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    r = client.post("/api/v1/auth/delete-account",
                    json={"password": "whatever123", "confirm": "DELETE"},
                    headers=_auth(token))
    assert r.status_code == 400
    assert r.json()["code"] == "account_email_not_bound"


# ---------- web deletion ----------

def test_web_delete_with_password():
    reg = _register("web-pw@example.com")
    seeded = _seed_account_data(reg["device_id"], "web-pw@example.com")
    r = client.post("/api/v1/account-deletion", json={
        "email": "web-pw@example.com", "password": "wrong-password",
        "confirm": "DELETE"})
    assert r.status_code == 401
    assert database.get_user_by_email("web-pw@example.com") is not None
    r = client.post("/api/v1/account-deletion", json={
        "email": "web-pw@example.com", "password": "password123",
        "confirm": "DELETE"})
    assert r.status_code == 200, r.text
    _assert_account_gone(reg["device_id"], "web-pw@example.com", seeded)
    # Second attempt: generic failure, no oracle.
    r = client.post("/api/v1/account-deletion", json={
        "email": "web-pw@example.com", "password": "password123",
        "confirm": "DELETE"})
    assert r.status_code == 401


@pytest.fixture
def fake_smtp(monkeypatch):
    sent = []
    monkeypatch.setattr(email_auth, "send_email",
                        lambda to, subject, body: sent.append(
                            {"to": to, "subject": subject, "body": body}))
    monkeypatch.setattr(email_auth, "smtp_configured", lambda: True)
    return sent


def test_web_delete_with_emailed_code(fake_smtp):
    reg = _register("web-code@example.com")
    seeded = _seed_account_data(reg["device_id"], "web-code@example.com")
    # Generic response for unknown email too, and no mail sent.
    r = client.post("/api/v1/account-deletion/request-code",
                    json={"email": "ghost-del@example.com"})
    assert r.status_code == 200
    assert fake_smtp == []
    r = client.post("/api/v1/account-deletion/request-code",
                    json={"email": "web-code@example.com"})
    assert r.status_code == 200, r.text
    assert len(fake_smtp) == 1
    assert "deletion" in fake_smtp[0]["subject"]
    code = CODE_RE.search(fake_smtp[0]["body"]).group(1)
    # Wrong code deletes nothing.
    r = client.post("/api/v1/account-deletion", json={
        "email": "web-code@example.com", "code": "000000",
        "confirm": "DELETE"})
    if code != "000000":
        assert r.status_code == 401
        assert database.get_user_by_email("web-code@example.com") is not None
    r = client.post("/api/v1/account-deletion", json={
        "email": "web-code@example.com", "code": code, "confirm": "DELETE"})
    assert r.status_code == 200, r.text
    _assert_account_gone(reg["device_id"], "web-code@example.com", seeded)


def test_reset_code_cannot_delete_account(fake_smtp):
    reg = _register("web-reset-code@example.com")
    _seed_account_data(reg["device_id"], "web-reset-code@example.com")
    r = client.post("/api/v1/auth/forgot-password",
                    json={"email": "web-reset-code@example.com"})
    assert r.status_code == 200, r.text
    code = CODE_RE.search(fake_smtp[-1]["body"]).group(1)
    r = client.post("/api/v1/account-deletion", json={
        "email": "web-reset-code@example.com", "code": code,
        "confirm": "DELETE"})
    assert r.status_code == 401
    assert database.get_user_by_email("web-reset-code@example.com") is not None


def test_web_delete_requires_confirmation():
    _register("web-noconfirm@example.com")
    r = client.post("/api/v1/account-deletion", json={
        "email": "web-noconfirm@example.com", "password": "password123",
        "confirm": "delete"})
    assert r.status_code == 400
    assert database.get_user_by_email("web-noconfirm@example.com") is not None


# ---------- transaction safety ----------

def test_deletion_rolls_back_on_failure():
    reg = _register("rollback@example.com")
    seeded = _seed_account_data(reg["device_id"], "rollback@example.com")
    with database.connect() as conn:
        conn.execute(
            "CREATE TRIGGER fail_user_delete BEFORE DELETE ON users"
            " BEGIN SELECT RAISE(ABORT, 'boom'); END")
    try:
        with pytest.raises(Exception):
            account_deletion.delete_account(
                reg["device_id"], "rollback@example.com")
    finally:
        with database.connect() as conn:
            conn.execute("DROP TRIGGER fail_user_delete")
    # All-or-nothing: account and content fully intact.
    assert database.get_user_by_email("rollback@example.com") is not None
    assert _rows("letters", "device_id = ?", (reg["device_id"],)) == 2
    assert _rows("memories", "device_id = ?", (reg["device_id"],)) == 1
    assert seeded["letter_id"]
    # And a retry after the failure succeeds.
    counts = account_deletion.delete_account(
        reg["device_id"], "rollback@example.com")
    assert counts["users"] == 1 and counts["letters"] == 2
    _assert_account_gone(reg["device_id"], "rollback@example.com", seeded)


def test_delete_unknown_account_raises_lookup():
    with pytest.raises(LookupError):
        account_deletion.delete_account("email-nope", "nope@example.com")


def test_in_app_delete_password_lockout():
    reg = _register("inapp-lock@example.com")
    for _ in range(5):
        r = client.post("/api/v1/auth/delete-account",
                        json={"password": "wrong-password",
                              "confirm": "DELETE"},
                        headers=_auth(reg["token"]))
        assert r.status_code == 401, r.text
    # Locked: even the correct password is refused for now.
    r = client.post("/api/v1/auth/delete-account",
                    json={"password": "password123", "confirm": "DELETE"},
                    headers=_auth(reg["token"]))
    assert r.status_code == 429, r.text
    assert database.get_user_by_email("inapp-lock@example.com") is not None


def test_backup_restore_cannot_resurrect_deleted_account():
    """Delete, restore the pre-deletion DB file, restart
    (init_db): the account tombstone replays before serving and
    the restored account is erased again."""
    import sqlite3 as _sqlite3
    from app.config import settings
    reg = _register("resurrect@example.com")
    seeded = _seed_account_data(reg["device_id"], "resurrect@example.com")
    backup = settings.DATA_DIR / "pre-delete-backup.db"
    src = _sqlite3.connect(str(settings.DB_PATH))
    dst = _sqlite3.connect(str(backup))
    src.backup(dst)
    dst.close()
    src.close()
    r = client.post("/api/v1/auth/delete-account",
                    json={"password": "password123", "confirm": "DELETE"},
                    headers=_auth(reg["token"]))
    assert r.status_code == 200, r.text
    assert database.get_user_by_email("resurrect@example.com") is None
    # Restore the old backup over the live DB.
    src = _sqlite3.connect(str(backup))
    dst = _sqlite3.connect(str(settings.DB_PATH))
    src.backup(dst)
    dst.close()
    src.close()
    assert database.get_user_by_email("resurrect@example.com") is not None
    # Startup recovery replays the account tombstone.
    database.init_db()
    _assert_account_gone(reg["device_id"], "resurrect@example.com", seeded)


def test_committed_tombstone_erase_failure_isolates_account():
    """Manifest committed but main-DB erase fails (dual-review
    P1): no success, data rolls back intact, but the account is
    isolated immediately — the old token dies — and a retry
    after the fault clears settles the committed tombstone."""
    reg = _register("erase-fail@example.com")
    seeded = _seed_account_data(reg["device_id"], "erase-fail@example.com")
    with database.connect() as conn:
        conn.execute(
            "CREATE TRIGGER fail_user_delete2 BEFORE DELETE ON users"
            " BEGIN SELECT RAISE(ABORT, 'boom'); END")
    try:
        r = client.post("/api/v1/auth/delete-account",
                        json={"password": "password123",
                              "confirm": "DELETE"},
                        headers=_auth(reg["token"]))
    finally:
        with database.connect() as conn:
            conn.execute("DROP TRIGGER fail_user_delete2")
    assert r.status_code == 503, r.text
    assert r.json()["code"] == "deletion_pending"
    # Erase transaction rolled back: account + content intact...
    assert database.get_user_by_email("erase-fail@example.com") is not None
    assert _rows("letters", "device_id = ?", (reg["device_id"],)) == 2
    assert _rows("memories", "device_id = ?", (reg["device_id"],)) == 1
    # ...but isolated: the pre-deletion token no longer works.
    r = client.get("/api/v1/auth/me", headers=_auth(reg["token"]))
    assert r.status_code == 401, r.text
    # Retry (web path; in-app token is dead by design) settles
    # the committed tombstone and finishes the erase.
    r = client.post("/api/v1/account-deletion", json={
        "email": "erase-fail@example.com", "password": "password123",
        "confirm": "DELETE"})
    assert r.status_code == 200, r.text
    _assert_account_gone(reg["device_id"], "erase-fail@example.com", seeded)


def test_login_and_delete_share_password_lockout():
    """Failures at login and at in-app deletion draw on ONE
    IP+email counter (dual-review suggestion)."""
    reg = _register("cross-lock@example.com")
    for _ in range(3):
        r = client.post("/api/v1/auth/login-email", json={
            "email": "cross-lock@example.com",
            "password": "wrong-password"})
        assert r.status_code == 401, r.text
    for _ in range(2):
        r = client.post("/api/v1/auth/delete-account",
                        json={"password": "wrong-password",
                              "confirm": "DELETE"},
                        headers=_auth(reg["token"]))
        assert r.status_code == 401, r.text
    # 3 + 2 = 5 shared failures: correct password now locked
    # at BOTH entry points.
    r = client.post("/api/v1/auth/delete-account",
                    json={"password": "password123", "confirm": "DELETE"},
                    headers=_auth(reg["token"]))
    assert r.status_code == 429, r.text
    r = client.post("/api/v1/auth/login-email", json={
        "email": "cross-lock@example.com", "password": "password123"})
    assert r.status_code == 429, r.text
    assert database.get_user_by_email("cross-lock@example.com") is not None


def test_short_privacy_texts_disclose_deletion_marker():
    """App offline text + /api/v1/privacy short text must match
    the public policy: minimal deletion marker retained."""
    import pathlib
    raw = (pathlib.Path(__file__).resolve().parents[2]
           / "app/app/src/main/res/raw/privacy_policy.txt")
    for text in (raw.read_text(encoding="utf-8"),
                 email_auth.PRIVACY_TEXT):
        assert "最小删除标记" in text
        assert "不透明设备编号" in text
        assert "不含邮箱与内容" in text
        assert "防旧备份恢复" in text


def test_earlier_committed_erase_failure_still_isolates_account():
    """Dual-review P1: an earlier committed memory tombstone
    whose erase keeps failing must not skip the later committed
    account tombstone — the account deletion still commits, its
    erase is attempted, and on failure the account is isolated
    (old token dead), never left usable."""
    from app import tombstones
    reg = _register("earlier-fail@example.com")
    seeded = _seed_account_data(reg["device_id"],
                                "earlier-fail@example.com")
    memory_id = seeded["memory_id"]
    with database.connect() as conn:
        conn.execute(
            "CREATE TRIGGER fail_memory_delete BEFORE DELETE ON"
            " memories BEGIN SELECT RAISE(ABORT, 'boom'); END")
    try:
        # Earlier committed record: memory tombstone commits,
        # erase fails, memory isolated.
        with pytest.raises(tombstones.TombstoneEraseFailed):
            database.delete_memory_for_device(
                reg["device_id"], memory_id)
        # Account deletion behind the stuck record: still
        # commits its own tombstone; erase also blocked by the
        # memories trigger, so the account must be isolated.
        r = client.post("/api/v1/account-deletion", json={
            "email": "earlier-fail@example.com",
            "password": "password123", "confirm": "DELETE"})
        assert r.status_code == 503, r.text
        assert r.json()["code"] == "deletion_pending"
        # Account data intact (erase rolled back) but token dead.
        assert database.get_user_by_email(
            "earlier-fail@example.com") is not None
        r = client.get("/api/v1/auth/me",
                       headers=_auth(reg["token"]))
        assert r.status_code == 401, r.text
    finally:
        with database.connect() as conn:
            conn.execute("DROP TRIGGER fail_memory_delete")
    # Fault cleared: web retry settles both tombstones.
    r = client.post("/api/v1/account-deletion", json={
        "email": "earlier-fail@example.com",
        "password": "password123", "confirm": "DELETE"})
    assert r.status_code == 200, r.text
    _assert_account_gone(reg["device_id"],
                         "earlier-fail@example.com", seeded)


def test_erase_and_isolate_failure_latches_fail_closed():
    """Dual-review P1: erase fails AND isolation fails -> not
    silently swallowed. The fail-closed latch refuses normal
    API traffic (health + web deletion retry stay reachable)
    until a replay confirms deletion; then it clears."""
    from app import tombstones
    reg = _register("fail-closed@example.com")
    _seed_account_data(reg["device_id"], "fail-closed@example.com")
    with database.connect() as conn:
        conn.execute(
            "CREATE TRIGGER fail_user_delete3 BEFORE DELETE ON"
            " users BEGIN SELECT RAISE(ABORT, 'boom'); END")
        conn.execute(
            "CREATE TRIGGER fail_device_update BEFORE UPDATE ON"
            " devices BEGIN SELECT RAISE(ABORT, 'boom'); END")
    try:
        r = client.post("/api/v1/auth/delete-account",
                        json={"password": "password123",
                              "confirm": "DELETE"},
                        headers=_auth(reg["token"]))
        assert r.status_code == 503, r.text
        assert tombstones.fail_closed_reason() is not None
        # Normal traffic refused, even with the (unrevoked)
        # token; health stays up for operators.
        r = client.get("/api/v1/auth/me",
                       headers=_auth(reg["token"]))
        assert r.status_code == 503, r.text
        assert r.json()["code"] == "deletion_pending"
        r = client.get("/api/v1/health")
        assert r.status_code == 200, r.text
    finally:
        with database.connect() as conn:
            conn.execute("DROP TRIGGER fail_user_delete3")
            conn.execute("DROP TRIGGER fail_device_update")
    # Web retry settles the committed tombstone and clears
    # the latch; normal traffic works again.
    r = client.post("/api/v1/account-deletion", json={
        "email": "fail-closed@example.com",
        "password": "password123", "confirm": "DELETE"})
    assert r.status_code == 200, r.text
    assert tombstones.fail_closed_reason() is None
    assert database.get_user_by_email(
        "fail-closed@example.com") is None
    reg2 = _register("after-fail-closed@example.com")
    r = client.get("/api/v1/auth/me", headers=_auth(reg2["token"]))
    assert r.status_code == 200, r.text


def test_public_pages_chinese_disclose_deletion_marker():
    """Public /privacy Chinese summary and /delete-account
    Chinese note must disclose the minimal deletion marker,
    matching the English text (dual-review P1)."""
    for path in ("/privacy", "/delete-account"):
        r = client.get(path)
        assert r.status_code == 200, r.text
        assert "最小删除标记" in r.text
        assert "不透明设备编号" in r.text
        assert "不含邮箱与内容" in r.text
        assert "防止恢复旧备份后账号数据复活" in r.text

def test_account_isolated_before_later_record_erase_completes():
    """Dual-review P1 race: committed records are erased one by
    one with IMMEDIATE isolation on failure. While a later
    record's erase is still in flight, an earlier account whose
    erase already failed must already be isolated — its token
    must not work in that window. (Batching all erases before
    any isolate left the token live until the loop ended.)"""
    import threading

    from app import tombstones
    reg = _register("immediate-isolate@example.com")
    seeded = _seed_account_data(reg["device_id"],
                                "immediate-isolate@example.com")
    other = database.create_memory("dev-immediate-other", CHAR,
                                   "note", "别人的记忆")

    def crash_after_manifest(stage):
        if stage == "after_manifest":
            raise tombstones.SimulatedCrash(stage)

    with database.connect() as conn:
        conn.execute(
            "CREATE TRIGGER fail_user_delete4 BEFORE DELETE ON"
            " users BEGIN SELECT RAISE(ABORT, 'boom'); END")
    try:
        # Account tombstone commits, crash before any erase:
        # token still live, deletion already irreversible.
        with pytest.raises(tombstones.SimulatedCrash):
            tombstones.delete_target(
                target_type="account", target_id=0,
                device_id=reg["device_id"], character_id=None,
                erase=database._erase_tombstone_target,
                isolate=lambda record: None,
                fault_hook=crash_after_manifest)
        # Later memory tombstone also commits (settle replay of
        # the account record fails+isolates as a no-op here so
        # the pre-recovery state keeps the token live), crash
        # before its erase loop.
        with pytest.raises(tombstones.SimulatedCrash):
            tombstones.delete_target(
                target_type="memory", target_id=other["id"],
                device_id="dev-immediate-other",
                character_id=CHAR,
                erase=database._erase_tombstone_target,
                isolate=lambda record: None,
                fault_hook=crash_after_manifest)
        r = client.get("/api/v1/auth/me",
                       headers=_auth(reg["token"]))
        assert r.status_code == 200, r.text

        entered_later_erase = threading.Event()
        release_later_erase = threading.Event()
        outcome: dict = {}

        def blocking_erase(record):
            if record.get("target_type") == "memory" and \
                    record.get("target_id") == other["id"]:
                entered_later_erase.set()
                assert release_later_erase.wait(timeout=10)
            database._erase_tombstone_target(record)

        def run_recovery():
            try:
                tombstones.recover(
                    erase=blocking_erase,
                    isolate=database._isolate_tombstone_target)
            except BaseException as exc:  # noqa: BLE001
                outcome["exc"] = exc

        worker = threading.Thread(target=run_recovery)
        worker.start()
        try:
            assert entered_later_erase.wait(timeout=10)
            # Later erase still in flight; the earlier account
            # erase already failed, so its token must be dead
            # NOW, not after the whole loop finishes.
            r = client.get("/api/v1/auth/me",
                           headers=_auth(reg["token"]))
            assert r.status_code == 401, r.text
        finally:
            release_later_erase.set()
            worker.join(timeout=10)
        assert not worker.is_alive()
        assert isinstance(outcome.get("exc"),
                          tombstones.TombstoneEraseFailed)
        assert database.get_memory(other["id"]) is None
    finally:
        with database.connect() as conn:
            conn.execute("DROP TRIGGER fail_user_delete4")
    # Fault cleared: web retry settles the account tombstone.
    r = client.post("/api/v1/account-deletion", json={
        "email": "immediate-isolate@example.com",
        "password": "password123", "confirm": "DELETE"})
    assert r.status_code == 200, r.text
    _assert_account_gone(reg["device_id"],
                         "immediate-isolate@example.com", seeded)


def test_fail_closed_latched_before_later_record_erase_completes():
    """Dual-review P1 race (isolate-failure twin): when an
    earlier account record fails BOTH erase and isolate, the
    fail-closed latch must be set immediately, in-loop — while
    a later record's erase is still in flight, normal API
    traffic must already get 503 deletion_pending, not wait
    for the loop to finish."""
    import threading

    from app import tombstones
    reg = _register("immediate-latch@example.com")
    seeded = _seed_account_data(reg["device_id"],
                                "immediate-latch@example.com")
    other = database.create_memory("dev-latch-other", CHAR,
                                   "note", "别人的记忆")

    def crash_after_manifest(stage):
        if stage == "after_manifest":
            raise tombstones.SimulatedCrash(stage)

    with database.connect() as conn:
        conn.execute(
            "CREATE TRIGGER fail_user_delete5 BEFORE DELETE ON"
            " users BEGIN SELECT RAISE(ABORT, 'boom'); END")
        conn.execute(
            "CREATE TRIGGER fail_device_update5 BEFORE UPDATE ON"
            " devices BEGIN SELECT RAISE(ABORT, 'boom'); END")
    try:
        with pytest.raises(tombstones.SimulatedCrash):
            tombstones.delete_target(
                target_type="account", target_id=0,
                device_id=reg["device_id"], character_id=None,
                erase=database._erase_tombstone_target,
                isolate=lambda record: None,
                fault_hook=crash_after_manifest)
        with pytest.raises(tombstones.SimulatedCrash):
            tombstones.delete_target(
                target_type="memory", target_id=other["id"],
                device_id="dev-latch-other", character_id=CHAR,
                erase=database._erase_tombstone_target,
                isolate=lambda record: None,
                fault_hook=crash_after_manifest)
        assert tombstones.fail_closed_reason() is None
        r = client.get("/api/v1/auth/me",
                       headers=_auth(reg["token"]))
        assert r.status_code == 200, r.text

        entered_later_erase = threading.Event()
        release_later_erase = threading.Event()
        outcome: dict = {}

        def blocking_erase(record):
            if record.get("target_type") == "memory" and \
                    record.get("target_id") == other["id"]:
                entered_later_erase.set()
                assert release_later_erase.wait(timeout=10)
            database._erase_tombstone_target(record)

        def run_recovery():
            try:
                tombstones.recover(
                    erase=blocking_erase,
                    isolate=database._isolate_tombstone_target)
            except BaseException as exc:  # noqa: BLE001
                outcome["exc"] = exc

        worker = threading.Thread(target=run_recovery)
        worker.start()
        try:
            assert entered_later_erase.wait(timeout=10)
            # Account erase+isolate already failed; latch must
            # already refuse traffic NOW.
            assert tombstones.fail_closed_reason() is not None
            r = client.get("/api/v1/auth/me",
                           headers=_auth(reg["token"]))
            assert r.status_code == 503, r.text
            assert r.json()["code"] == "deletion_pending"
            r = client.get("/api/v1/health")
            assert r.status_code == 200, r.text
        finally:
            release_later_erase.set()
            worker.join(timeout=10)
        assert not worker.is_alive()
        assert isinstance(outcome.get("exc"),
                          tombstones.TombstoneIsolationFailed)
    finally:
        with database.connect() as conn:
            conn.execute("DROP TRIGGER fail_user_delete5")
            conn.execute("DROP TRIGGER fail_device_update5")
    r = client.post("/api/v1/account-deletion", json={
        "email": "immediate-latch@example.com",
        "password": "password123", "confirm": "DELETE"})
    assert r.status_code == 200, r.text
    assert tombstones.fail_closed_reason() is None
    _assert_account_gone(reg["device_id"],
                         "immediate-latch@example.com", seeded)
