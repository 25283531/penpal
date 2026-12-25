#!/usr/bin/env bash
# Slowfriend one-click backup pack.
# Usage: ./backup.sh [SRC_DIR] [OUT_DIR] [--with-image] [--include-tunnel-token]
#   SRC_DIR  deployment dir (default /opt/slowfriend)
#   OUT_DIR  where the .tar.gz lands (default SRC_DIR/backups)
# Packs: data/ (SQLite via online-backup API, WAL-safe, no service stop),
#        .env, docker-compose.yml, these deploy scripts,
#        manifest+sha256.
# The pack contains secrets (.env, data/.encryption.key, tombstone
# HMAC key) -> umask 077, file chmod 600. Move it over SSH/scp
# only, never through chat or a public link. The R2 backup
# encryption key (.backup-encryption-key) and R2 credentials are
# deliberately NOT packed: keep the encryption key backed up
# separately/offline, or R2 .enc backups cannot be decrypted.
set -euo pipefail
umask 077
SRC="/opt/slowfriend"; OUT=""; WITH_IMAGE=0; WITH_TOKEN=0
for a in "$@"; do
  case "$a" in
    --with-image) WITH_IMAGE=1 ;;
    --include-tunnel-token) WITH_TOKEN=1 ;;
    --*) echo "ERROR: unknown option $a" >&2; exit 1 ;;
    *) if [ "$SRC" = "/opt/slowfriend" ] && [ -z "${SRC_SET:-}" ]; then
         SRC="$a"; SRC_SET=1
       elif [ -z "$OUT" ]; then OUT="$a"
       else echo "ERROR: too many arguments" >&2; exit 1; fi ;;
  esac
done
OUT="${OUT:-$SRC/backups}"
[ -d "$SRC/data" ] || { echo "ERROR: $SRC/data not found" >&2; exit 1; }
mkdir -p "$OUT"
# The default backups dir holds secret-bearing packs; keep it
# private. A caller-chosen OUT (e.g. /root) is left as-is.
[ "$OUT" = "$SRC/backups" ] && chmod 700 "$OUT"
STAMP="$(date +%Y%m%d-%H%M%S)"
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
mkdir -p "$WORK/pkg/data"

echo "== sqlite online backup (service keeps running) =="
python3 - "$SRC/data" "$WORK/pkg/data" <<'PY'
import sqlite3, sys, os, shutil
src_dir, dst_dir = sys.argv[1], sys.argv[2]
for name in sorted(os.listdir(src_dir)):
    src = os.path.join(src_dir, name)
    if os.path.islink(src):
        # Never follow a symlink out of the data dir into the pack.
        print(f"skipped symlink {name}")
    elif name.endswith((".db", ".sqlite", ".sqlite3")) and os.path.isfile(src):
        con = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        dst = sqlite3.connect(os.path.join(dst_dir, name))
        con.backup(dst); dst.close(); con.close()
        print(f"backed up {name}")
    elif name.endswith(("-wal", "-shm")):
        continue  # folded into the online backup
    elif os.path.isdir(src):
        shutil.copytree(src, os.path.join(dst_dir, name), symlinks=True)
        print(f"copied dir {name}/")
    elif os.path.isfile(src):
        shutil.copy2(src, os.path.join(dst_dir, name))
        print(f"copied {name}")
PY

for f in .env docker-compose.yml; do
  [ -f "$SRC/$f" ] && cp -p "$SRC/$f" "$WORK/pkg/$f" && echo "packed $f"
done
# Ship the ops scripts inside the pack so a fresh server can
# restore/verify without first cloning the repo. Prefer the
# copies next to this script; fall back to SRC.
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
for f in backup.sh backup-r2.py restore.sh verify.sh MIGRATION.md; do
  if [ -f "$SCRIPT_DIR/$f" ]; then cp -p "$SCRIPT_DIR/$f" "$WORK/pkg/$f"
  elif [ -f "$SRC/$f" ]; then cp -p "$SRC/$f" "$WORK/pkg/$f"; fi
done
if [ "$WITH_TOKEN" = 1 ] && [ -f "$SRC/.tunnel-token" ]; then
  cp -p "$SRC/.tunnel-token" "$WORK/pkg/.tunnel-token"; echo "packed .tunnel-token (sensitive!)"
fi

# Pinned image tag (compose requires IMAGE_TAG, no default).
# IMAGE_TAG lives in .env on the server and must be a commit
# sha; record it in the manifest so a restore can prove which
# build the data was backed up under. The tag itself is not a
# secret. Never source .env (it is data, not code).
IMAGE_TAG_VALUE="${IMAGE_TAG:-}"
if [ -z "$IMAGE_TAG_VALUE" ] && [ -f "$SRC/.env" ]; then
  IMAGE_TAG_VALUE="$(sed -n 's/^IMAGE_TAG=//p' "$SRC/.env" | tail -n1 | tr -d '"'"'"' \r')"
fi
if ! printf '%s' "$IMAGE_TAG_VALUE" | grep -Eq '^[0-9a-f]{7,40}$'; then
  echo "WARNING: IMAGE_TAG is not pinned to a commit sha" >&2
  echo "('${IMAGE_TAG_VALUE:-<empty>}'); restore.sh will REFUSE" >&2
  echo "this pack until the operator supplies IMAGE_TAG=<sha>." >&2
  echo "Pin IMAGE_TAG in $SRC/.env." >&2
fi
IMAGE_REF="ghcr.io/25283531/penpal-backend:${IMAGE_TAG_VALUE:-latest}"
if [ "$WITH_IMAGE" = 1 ]; then
  echo "== docker save $IMAGE_REF (large) =="
  docker save "$IMAGE_REF" | gzip > "$WORK/pkg/backend-image.tar.gz"
fi

# manifest + checksums
{
  echo "created_at=$(date -Is)"; echo "src=$SRC"; echo "host=$(hostname)"
  echo "image=$IMAGE_REF"
  echo "with_image=$WITH_IMAGE with_tunnel_token=$WITH_TOKEN"
} > "$WORK/pkg/MANIFEST.txt"
(cd "$WORK/pkg" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)

PACK="$OUT/slowfriend-backup-$STAMP.tar.gz"
tar -czf "$PACK" -C "$WORK/pkg" .
chmod 600 "$PACK"
echo "== verify pack =="
tar -tzf "$PACK" >/dev/null && echo "tar OK"
ls -lh "$PACK"; sha256sum "$PACK"
echo "Done. Copy to the new server with scp, then run restore.sh there."
echo "NOTE: this is a PLAINTEXT pack (secrets inside). backup-r2.py"
echo "deletes it after encrypted upload; manual packs must be"
echo "deleted by hand once safely transferred."
