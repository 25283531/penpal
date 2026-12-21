#!/usr/bin/env bash
# Slowfriend one-click backup pack.
# Usage: ./backup.sh [SRC_DIR] [OUT_DIR] [--with-image] [--include-tunnel-token]
#   SRC_DIR  deployment dir (default /opt/slowfriend)
#   OUT_DIR  where the .tar.gz lands (default SRC_DIR/backups)
# Packs: data/ (SQLite via online-backup API, WAL-safe, no service stop),
#        data/photos/ if present, .env, docker-compose.yml, manifest+sha256.
# The pack contains secrets (.env) -> file is chmod 600. Move it over SSH/scp
# only, never through chat or a public link.
set -euo pipefail
SRC="${1:-/opt/slowfriend}"; OUT="${2:-$SRC/backups}"
WITH_IMAGE=0; WITH_TOKEN=0
for a in "$@"; do
  [ "$a" = "--with-image" ] && WITH_IMAGE=1
  [ "$a" = "--include-tunnel-token" ] && WITH_TOKEN=1
done
[ -d "$SRC/data" ] || { echo "ERROR: $SRC/data not found" >&2; exit 1; }
mkdir -p "$OUT"
STAMP="$(date +%Y%m%d-%H%M%S)"
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
mkdir -p "$WORK/pkg/data"

echo "== sqlite online backup (service keeps running) =="
python3 - "$SRC/data" "$WORK/pkg/data" <<'PY'
import sqlite3, sys, os, shutil
src_dir, dst_dir = sys.argv[1], sys.argv[2]
for name in os.listdir(src_dir):
    src = os.path.join(src_dir, name)
    if name.endswith((".db", ".sqlite", ".sqlite3")) and os.path.isfile(src):
        con = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        dst = sqlite3.connect(os.path.join(dst_dir, name))
        con.backup(dst); dst.close(); con.close()
        print(f"backed up {name}")
    elif name.endswith(("-wal", "-shm")):
        continue  # folded into the online backup
    elif os.path.isdir(src):
        shutil.copytree(src, os.path.join(dst_dir, name))
        print(f"copied dir {name}/")
    elif os.path.isfile(src):
        shutil.copy2(src, os.path.join(dst_dir, name))
        print(f"copied {name}")
PY

for f in .env docker-compose.yml; do
  [ -f "$SRC/$f" ] && cp -p "$SRC/$f" "$WORK/pkg/$f" && echo "packed $f"
done
if [ "$WITH_TOKEN" = 1 ] && [ -f "$SRC/.tunnel-token" ]; then
  cp -p "$SRC/.tunnel-token" "$WORK/pkg/.tunnel-token"; echo "packed .tunnel-token (sensitive!)"
fi
if [ "$WITH_IMAGE" = 1 ]; then
  IMG="$(grep -m1 'image:' "$SRC/docker-compose.yml" | awk '{print $2}')"
  echo "== docker save $IMG (large) =="
  docker save "$IMG" | gzip > "$WORK/pkg/backend-image.tar.gz"
fi

# manifest + checksums
{
  echo "created_at=$(date -Is)"; echo "src=$SRC"; echo "host=$(hostname)"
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
