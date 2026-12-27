"""Prelaunch batch B (ops) regression tests.

Covers:
- POST /letters/process-due per-account cooldown (60s default;
  conftest disables it for legacy suites, these tests re-enable)
- generic LLMError -> exponential next_retry_at backoff with cap
  + one-time aggregate alert (previously only ReviewRejected
  backed off, LLMError retried at full cadence forever)
- admin first-time setup gate: one-time PENPAL_ADMIN_SETUP_TOKEN,
  secure default (remote refused / genuine localhost only) when
  unset, atomic check+write, anonymous /admin/status must not
  reveal password_set
- health build_sha env injection
- static guards for the ops files shipped in this batch
  (backup plaintext deletion, IMAGE_TAG pin, CI PR build-only +
  test dependency + timeouts)

Shared-DB suite: admin state is saved/restored around admin
tests; device/email ids are prefixed "b-ops-".
"""
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-b-ops-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app import admin, database, email_auth, main, replies  # noqa: E402
from app.llm import LLMError  # noqa: E402
from app.main import app  # noqa: E402

database.init_db()
client = TestClient(app)
REPO_ROOT = Path(__file__).resolve().parents[2]
SETUP_TOKEN = "b-ops-setup-token-0123456789abcdef"


def _registered(email):
    token, code, _ = email_auth.create_captcha()
    r = client.post("/api/v1/auth/register", json={
        "email": email, "password": "password123",
        "birth_date": "1996-06-15", "display_name": "阿辉",
        "captcha_token": token, "captcha_text": code,
    })
    assert r.status_code == 200, r.text
    return r.json()["token"], r.json()["device_id"]


def _auth(tok):
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture(autouse=True)
def _cleanup_b_ops_letters():
    """Shared-DB suite: due letters created here (especially
    backoff-gated ones) must not leak into later modules'
    process_all_due_replies aggregate counts."""
    yield
    with database.connect() as conn:
        conn.execute(
            "DELETE FROM review_attempts WHERE letter_id IN"
            " (SELECT id FROM letters WHERE device_id LIKE 'b-ops-%')")
        conn.execute(
            "DELETE FROM letters WHERE device_id LIKE 'b-ops-%'")


@pytest.fixture
def admin_uninitialized():
    """No admin password, no sessions, no setup token env;
    restore whatever was there afterwards."""
    saved_hash = database.get_setting("admin.password_hash", "")
    saved_token = os.environ.pop("PENPAL_ADMIN_SETUP_TOKEN", None)
    database.set_setting("admin.password_hash", "")
    with database.connect() as conn:
        conn.execute("DELETE FROM admin_sessions")
        conn.execute(
            "DELETE FROM login_attempts WHERE kind = 'admin_setup'")
    yield
    database.set_setting("admin.password_hash", saved_hash)
    with database.connect() as conn:
        conn.execute("DELETE FROM admin_sessions")
        conn.execute(
            "DELETE FROM login_attempts WHERE kind = 'admin_setup'")
    if saved_token is not None:
        os.environ["PENPAL_ADMIN_SETUP_TOKEN"] = saved_token


# ---------- process-due cooldown ----------

def test_process_due_cooldown_per_account(monkeypatch):
    monkeypatch.setenv("PENPAL_PROCESS_DUE_COOLDOWN_SECONDS", "60")
    main._process_due_last.clear()
    tok, _ = _registered("b-ops-cool1@example.com")
    tok2, _ = _registered("b-ops-cool2@example.com")
    r = client.post("/api/v1/letters/process-due", json={},
                    headers=_auth(tok))
    assert r.status_code == 200, r.text
    # Same account again inside the window: 429 + Retry-After.
    r = client.post("/api/v1/letters/process-due", json={},
                    headers=_auth(tok))
    assert r.status_code == 429, r.text
    assert r.json()["code"] == "rate_limited"
    assert 1 <= int(r.headers["Retry-After"]) <= 60
    # A different account is unaffected.
    r = client.post("/api/v1/letters/process-due", json={},
                    headers=_auth(tok2))
    assert r.status_code == 200, r.text
    # The scheduler path is not cooldown-limited.
    result = replies.process_due_replies("b-ops-no-such-device")
    assert result["processed"] == 0
    main._process_due_last.clear()


def test_process_due_cooldown_default_is_60(monkeypatch):
    monkeypatch.delenv("PENPAL_PROCESS_DUE_COOLDOWN_SECONDS",
                       raising=False)
    assert main._process_due_cooldown_seconds() == 60
    monkeypatch.setenv("PENPAL_PROCESS_DUE_COOLDOWN_SECONDS", "junk")
    assert main._process_due_cooldown_seconds() == 60


# ---------- LLMError backoff ----------

def _due_letter(device, text="你好，最近有点累，想跟你聊聊。"):
    return database.create_user_letter(
        device, "US01", text, "2020-01-01T00:00:00+00:00", False,
        status="in_transit")


def _violation_count(vtype):
    return sum(r["count"] for r in database.violation_summary()
               if r["type"] == vtype)


def test_llm_error_sets_backoff_and_gates_next_pass():
    device = "b-ops-llm-device"
    letter = _due_letter(device)
    with patch.object(replies, "generate_reply_text",
                      side_effect=LLMError("provider down")):
        result = replies.process_due_replies(device)
    assert result["failed"] == 1 and result["replied"] == 0
    detail = result["details"][0]
    assert detail["code"] == "reply_generation_failed"
    assert detail["attempts"] == 1
    assert detail["next_retry_at"]  # backoff written
    state = database.review_attempt_state(letter["id"])
    assert state["last_error_code"] == "reply_generation_failed"
    assert state["next_retry_at"] == detail["next_retry_at"]
    # Immediate next pass: gated, no generation call at all.
    with patch.object(replies, "generate_reply_text",
                      side_effect=AssertionError("backoff must gate")):
        result = replies.process_due_replies(device)
    assert result["queued"] == 1 and result["failed"] == 0
    detail = result["details"][0]
    assert detail["status"] == "queued_llm"
    assert detail["code"] == "llm_error_backoff"
    # Scheduler aggregation counts the backoff code.
    with patch.object(replies, "generate_reply_text",
                      side_effect=AssertionError("backoff must gate")):
        agg = replies.process_all_due_replies()
    assert agg["error_counts"].get("llm_error_backoff", 0) >= 1
    # After the window (injectable pass clock) it retries, replies,
    # and the retry ledger is cleared by the claim.
    with patch.object(replies, "generate_reply_text",
                      return_value="我是 Maggie，谢谢你的来信，慢慢聊。"):
        result = replies.process_due_replies(
            device, day="2999-01-01T00:00:00+00:00")
    assert result["replied"] == 1
    assert database.review_attempt_state(letter["id"]) is None


def test_llm_failure_backoff_doubles_caps_and_alerts_once():
    device = "b-ops-llm-cap-device"
    letter = _due_letter(device)
    before = _violation_count(database.LLM_EXHAUSTED_ALERT)
    delays = []
    for _ in range(database.LLM_MAX_ATTEMPTS + 3):
        state = database.record_llm_failure(letter["id"])
        retry = datetime.fromisoformat(state["next_retry_at"])
        delays.append(retry - datetime.now(timezone.utc))
    # First delay ~base (5 min), growth is exponential, and the
    # delay never exceeds the 6h cap (small clock slack allowed).
    assert timedelta(minutes=4) < delays[0] <= timedelta(minutes=5)
    assert delays[1] > delays[0] * 1.5
    cap = timedelta(minutes=database.LLM_FAILURE_MAX_MINUTES)
    assert all(d <= cap for d in delays)
    assert delays[-1] > cap - timedelta(minutes=1)
    # One-time aggregate alert at exhaustion, not per retry.
    assert _violation_count(database.LLM_EXHAUSTED_ALERT) == before + 1
    state = database.review_attempt_state(letter["id"])
    assert state["attempts"] == database.LLM_MAX_ATTEMPTS + 3
    assert state["alerted"] == 1


def test_content_filter_llm_error_also_backs_off():
    device = "b-ops-filter-device"
    letter = _due_letter(device)
    with patch.object(
            replies, "generate_reply_text",
            side_effect=LLMError("reply failed content filter")):
        result = replies.process_due_replies(device)
    detail = result["details"][0]
    assert detail["code"] == "content_filter_failed"
    assert detail["next_retry_at"]
    assert database.review_attempt_state(
        letter["id"])["last_error_code"] == "content_filter_failed"


# ---------- admin setup gate ----------

def test_admin_status_anonymous_hides_password_set(admin_uninitialized):
    r = client.get("/api/v1/admin/status")
    assert r.status_code == 200
    assert r.json() == {"authenticated": False}
    assert "password_set" not in r.json()


def test_admin_setup_remote_refused_without_token(admin_uninitialized):
    # TestClient's client host is not loopback: with no env token
    # configured, remote first-time setup is refused (secure
    # default) and no password is set.
    r = client.post("/api/v1/admin/setup",
                    json={"password": "first-admin-password"})
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "admin_setup_forbidden"
    assert database.get_setting("admin.password_hash", "") == ""


def test_admin_setup_token_required_and_one_time(
        admin_uninitialized, monkeypatch):
    monkeypatch.setenv("PENPAL_ADMIN_SETUP_TOKEN", SETUP_TOKEN)
    # Missing / wrong token: refused, nothing set.
    for payload in ({"password": "first-admin-password"},
                    {"password": "first-admin-password",
                     "setup_token": "wrong-token-wrong-token"}):
        r = client.post("/api/v1/admin/setup", json=payload)
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "admin_setup_forbidden"
    assert database.get_setting("admin.password_hash", "") == ""
    # Correct token: setup succeeds and logs the operator in.
    c = TestClient(app)
    r = c.post("/api/v1/admin/setup", json={
        "password": "first-admin-password", "setup_token": SETUP_TOKEN})
    assert r.status_code == 200, r.text
    r = c.get("/api/v1/admin/status")
    assert r.json() == {"authenticated": True, "password_set": True}
    # One-time: even with the token, setup cannot run again.
    r = c.post("/api/v1/admin/setup", json={
        "password": "second-admin-password", "setup_token": SETUP_TOKEN})
    assert r.status_code == 400, r.text
    assert r.json()["code"] == "admin_password_already_set"
    # Without the token the refusal is identical whether or not a
    # password exists (no initialization oracle).
    r = TestClient(app).post(
        "/api/v1/admin/setup", json={"password": "third-password-x"})
    assert r.status_code == 403
    # Login with the set password still works (production path).
    r = TestClient(app).post(
        "/api/v1/admin/login", json={"password": "first-admin-password"})
    assert r.status_code == 200, r.text


def test_admin_setup_token_guessing_locks_out(
        admin_uninitialized, monkeypatch):
    monkeypatch.setenv("PENPAL_ADMIN_SETUP_TOKEN", SETUP_TOKEN)
    for _ in range(3):
        r = client.post("/api/v1/admin/setup", json={
            "password": "first-admin-password",
            "setup_token": "guessed-token-guessed-token"})
        assert r.status_code == 403, r.text
    # Locked: even the correct token is refused for now.
    r = client.post("/api/v1/admin/setup", json={
        "password": "first-admin-password", "setup_token": SETUP_TOKEN})
    assert r.status_code == 429, r.text
    assert r.json()["code"] == "rate_limited"
    assert int(r.headers["Retry-After"]) > 0
    assert database.get_setting("admin.password_hash", "") == ""


def test_admin_setup_weak_configured_token_refused(
        admin_uninitialized, monkeypatch):
    monkeypatch.setenv("PENPAL_ADMIN_SETUP_TOKEN", "short")
    r = client.post("/api/v1/admin/setup", json={
        "password": "first-admin-password", "setup_token": "short"})
    assert r.status_code == 403, r.text
    assert database.get_setting("admin.password_hash", "") == ""


def test_admin_setup_localhost_only_without_token(admin_uninitialized):
    local = TestClient(app, client=("127.0.0.1", 50000))
    r = local.post("/api/v1/admin/setup",
                   json={"password": "local-admin-password"})
    assert r.status_code == 200, r.text


def test_admin_setup_loopback_behind_tunnel_is_not_local(
        admin_uninitialized):
    # Behind Cloudflare Tunnel every remote visitor arrives from
    # 127.0.0.1 but carries forwarding headers; that must not
    # count as a local request.
    local = TestClient(app, client=("127.0.0.1", 50000))
    r = local.post(
        "/api/v1/admin/setup",
        json={"password": "tunnel-admin-password"},
        headers={"CF-Connecting-IP": "203.0.113.9",
                 "X-Forwarded-For": "203.0.113.9"})
    assert r.status_code == 403, r.text
    assert database.get_setting("admin.password_hash", "") == ""


def test_admin_setup_atomic_single_winner(admin_uninitialized):
    results = []

    def attempt(n):
        results.append(database.try_initialize_admin_password(
            admin.hash_password(f"race-password-{n}")))

    threads = [threading.Thread(target=attempt, args=(i,))
               for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [False, False, False, True]
    # A later attempt never overwrites the winner.
    winner = database.get_setting("admin.password_hash", "")
    assert winner
    assert database.try_initialize_admin_password(
        admin.hash_password("late-password")) is False
    assert database.get_setting("admin.password_hash", "") == winner


# ---------- health build_sha ----------

def test_health_build_sha_from_env(monkeypatch):
    monkeypatch.setenv("PENPAL_BUILD_SHA", "abc1234deadbeef")
    r = client.get("/api/v1/health")
    assert r.status_code == 200
    assert r.json()["build_sha"] == "abc1234deadbeef"
    monkeypatch.delenv("PENPAL_BUILD_SHA")
    monkeypatch.delenv("IMAGE_TAG", raising=False)
    r = client.get("/api/v1/health")
    assert r.json()["build_sha"] == "unknown"


# ---------- ops files shipped in this batch (static guards) ----------

def _read(rel):
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


def test_backup_r2_deletes_plaintext_after_upload():
    src = _read("deploy/slowfriend-sg/backup-r2.py")
    assert "os.remove(src)" in src
    assert "deleted local plaintext pack" in src
    # No credential material in the repo copy: only file paths /
    # env placeholders.
    assert "R2_SECRET_ACCESS_KEY" in src  # key name, not a value
    assert ".r2-credentials" in src


def test_restore_drops_local_tombstone_ledger_for_remote_replay():
    src = _read("deploy/slowfriend-sg/restore.sh")
    assert "memory_tombstones.jsonl" in src
    assert "PENPAL_TOMBSTONE_OBJECT_ENDPOINT" in src
    assert "replay from remote" in src


def test_compose_pins_image_tag_and_injects_build_sha():
    src = _read("deploy/slowfriend-sg/docker-compose.yml")
    # No :latest fallback anywhere: unpinned compose up must
    # fail fast (ChatGPT P1 on PR #32).
    assert "IMAGE_TAG:-latest" not in src
    assert "penpal-backend:${IMAGE_TAG:?" in src
    assert 'PENPAL_BUILD_SHA: "${IMAGE_TAG:?' in src
    assert "PENPAL_ADMIN_SETUP_TOKEN" in src
    # Crisis fallback region likewise explicit, no silent US.
    assert "CRISIS_REGION:-" not in src
    assert 'CRISIS_REGION: "${CRISIS_REGION:?' in src


def _make_restore_pack(tmp_path, env_text):
    import hashlib
    import tarfile
    import tempfile
    tmp_path = Path(tempfile.mkdtemp(dir=tmp_path))
    pkg = tmp_path / "pkg"
    (pkg / "data").mkdir(parents=True)
    (pkg / "data" / "penpal.db").write_bytes(b"fake-db")
    (pkg / ".env").write_text(env_text)
    (pkg / "MANIFEST.txt").write_text("image=test\n")
    lines = []
    for p in sorted(pkg.rglob("*")):
        if p.is_file():
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
            lines.append(f"{digest}  ./{p.relative_to(pkg)}")
    (pkg / "SHA256SUMS").write_text("\n".join(lines) + "\n")
    pack = tmp_path / "pack.tar.gz"
    with tarfile.open(pack, "w:gz") as tf:
        tf.add(pkg, arcname=".")
    # Stub docker: compose version / image inspect / compose up.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "docker"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    return pack, bindir


def _run_restore(tmp_path, env_text, extra_env=None):
    import os
    import subprocess
    import tempfile
    pack, bindir = _make_restore_pack(tmp_path, env_text)
    dest = Path(tempfile.mkdtemp(dir=tmp_path)) / "dest"
    dest.mkdir()
    (dest / "keep.txt").write_text("old")
    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env.pop("IMAGE_TAG", None)
    env.pop("CRISIS_REGION", None)
    env.update(extra_env or {})
    script = REPO_ROOT / "deploy" / "slowfriend-sg" / "restore.sh"
    proc = subprocess.run(
        ["bash", str(script), str(pack), str(dest)],
        capture_output=True, text=True, env=env)
    return proc, dest


def test_restore_refuses_unpinned_image_tag(tmp_path):
    for env_text in ("CRISIS_REGION=CN\n",
                     "IMAGE_TAG=latest\nCRISIS_REGION=CN\n",
                     "IMAGE_TAG=\nCRISIS_REGION=CN\n"):
        proc, dest = _run_restore(tmp_path, env_text)
        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert "Refusing to restore with :latest" in proc.stderr
        # DEST untouched: refused before moving it aside.
        assert (dest / "keep.txt").read_text() == "old"


def test_restore_refuses_missing_crisis_region(tmp_path):
    sha = "a" * 40
    proc, dest = _run_restore(tmp_path, f"IMAGE_TAG={sha}\n")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "CRISIS_REGION must be set explicitly" in proc.stderr
    assert (dest / "keep.txt").read_text() == "old"


def test_restore_pinned_sha_proceeds_and_persists_env(tmp_path):
    sha = "b" * 40
    proc, dest = _run_restore(
        tmp_path, "", extra_env={"IMAGE_TAG": sha,
                                 "CRISIS_REGION": "cn"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    env_text = (dest / ".env").read_text()
    assert f"IMAGE_TAG={sha}" in env_text
    assert "CRISIS_REGION=CN" in env_text


def test_ci_docker_depends_on_tests_and_pr_never_pushes():
    src = _read(".github/workflows/docker.yml")
    assert "pull_request:" in src
    assert "needs: test" in src
    assert "push: ${{ github.event_name != 'pull_request' }}" in src
    assert "timeout-minutes:" in src
    backend = _read(".github/workflows/backend.yml")
    assert "timeout-minutes:" in backend
