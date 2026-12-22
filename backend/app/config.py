"""Configuration — env vars only for NON-SECRET server settings.

All API keys and admin-editable config live in the SQLite `settings`
table and are edited in the web admin console (/admin). Nothing secret
is read from env — except JWT_SECRET, which is kept only as a legacy
override (new installs auto-generate the signing secret into the
settings table; see database.get_or_create_jwt_secret).

Penpal is an independent service: port 7000, its own SQLite file
(`penpal.db`) and its own Fernet key. It shares nothing at runtime
with the future-me service on port 6999.

Batch 2 deletion tombstones (app/tombstones.py, 定稿 §2.5) read
their own env at call time (so tests/deploy can point them without
reimporting): PENPAL_TOMBSTONE_INDEPENDENT_DIR (local independent
directory), PENPAL_TOMBSTONE_OBJECT_ENDPOINT / _BUCKET / _PREFIX /
_ACCESS_KEY / _SECRET_KEY / _REGION (S3-compatible independent
fault domain; when endpoint+bucket are set they win over the local
directory), PENPAL_TOMBSTONE_HMAC_KEY / _HMAC_KEY_VERSION /
_HMAC_KEYS_JSON (signing keys; default is a 0600 key file in
DATA_DIR). See docs/memory-batch2.md for the fault model — the
local-directory fallback is NOT an independent fault domain when it
shares the main volume, and deletion promises are worded to match.
"""
import os
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


class Settings:
    HOST: str = _env("HOST", "0.0.0.0")
    PORT: int = int(_env("PORT", "7000"))
    DATA_DIR: Path = Path(_env("DATA_DIR", str(Path(__file__).resolve().parent.parent / "data")))
    DB_PATH: Path = DATA_DIR / "penpal.db"
    # Deployment region for crisis-resource numbers (see crisis.py).
    # Non-secret; MUST match where users actually are, and the
    # numbers for that region must be verified before launch.
    CRISIS_REGION: str = _env("CRISIS_REGION", "CN")


settings = Settings()
