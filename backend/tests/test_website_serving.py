"""Official website served from the backend image (root domain).

The Docker build bakes website/dist into app/static/website; these
tests point WEBSITE_DIR at a temp fixture site and assert the routing
contract: / serves the site on the root/www host, api.* keeps the old
/admin redirect, /privacy + /delete-account are untouched, assets are
whitelisted, and a missing site (dev checkout) falls back to /admin.
"""
import os
import tempfile

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="penpal-test-"))
os.environ.setdefault("JWT_SECRET", "test-secret")

from app import database, main  # noqa: E402

database.init_db()
client = TestClient(main.app, follow_redirects=False)


@pytest.fixture()
def site(tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text(
        "<html><body>Slowfriend AI virtual characters 18+</body></html>")
    (tmp_path / "styles.css").write_text("body{}")
    (tmp_path / "app.js").write_text("void 0")
    (tmp_path / "favicon.svg").write_text("<svg/>")
    (tmp_path / "assets" / "photos").mkdir(parents=True)
    (tmp_path / "assets" / "photos" / "US01.jpg").write_bytes(b"\xff\xd8fake")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "characters.json").write_text('{"characters":[]}')
    monkeypatch.setattr(main, "WEBSITE_DIR", tmp_path)
    return tmp_path


def test_root_serves_website_on_root_and_www(site):
    for host in ("slowfriend.app", "www.slowfriend.app"):
        r = client.get("/", headers={"host": host})
        assert r.status_code == 200, host
        assert "Slowfriend" in r.text
        assert r.headers["content-type"].startswith("text/html")


def test_root_on_api_host_still_redirects_to_admin(site):
    r = client.get("/", headers={"host": "api.slowfriend.app"})
    assert r.status_code == 302
    assert r.headers["location"] == "/admin"


def test_root_without_built_site_falls_back_to_admin(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "WEBSITE_DIR", tmp_path / "missing")
    r = client.get("/", headers={"host": "slowfriend.app"})
    assert r.status_code == 302
    assert r.headers["location"] == "/admin"


def test_website_assets_and_photo(site):
    # Fixed-URL CSS/JS cache short (300s) so deploys don't pair a fresh
    # homepage with stale assets; favicon/photos keep the 1-day cache.
    r = client.get("/styles.css")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "public, max-age=300"
    r = client.get("/app.js")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "public, max-age=300"
    r = client.get("/favicon.svg")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "public, max-age=86400"
    r = client.get("/assets/photos/US01.jpg")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/jpeg")
    r = client.get("/data/characters.json")
    assert r.status_code == 200
    assert r.json() == {"characters": []}


def test_website_photo_rejects_traversal_and_unknown(site):
    for path in ("/assets/photos/..%2Findex.html",
                 "/assets/photos/US01.png",
                 "/assets/photos/ZZ99.jpg"):
        assert client.get(path).status_code == 404, path


def test_privacy_delete_account_admin_unaffected(site):
    for path in ("/privacy", "/delete-account", "/admin"):
        r = client.get(path, headers={"host": "slowfriend.app"})
        assert r.status_code == 200, path
        assert "Slowfriend AI virtual" not in r.text or path == "/admin"
