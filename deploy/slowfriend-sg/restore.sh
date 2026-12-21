#!/usr/bin/env bash
# Slowfriend one-click restore on a NEW server.
# Usage: ./restore.sh <slowfriend-backup-YYYYMMDD-HHMMSS.tar.gz> [DEST_DIR]
#   DEST_DIR default /opt/slowfriend
# Prereq: docker + compose plugin installed. Existing DEST is moved aside
# to DEST.pre-restore-<stamp>, never deleted.
set -euo pipefail
PACK="${1:?usage: restore.sh <backup.tar.gz> [DEST_DIR]}"
DEST="${2:-/opt/slowfriend}"
command -v docker >/dev/null || { echo "ERROR: docker not installed" >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "ERROR: docker compose plugin missing" >&2; exit 1; }

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
tar -xzf "$PACK" -C "$WORK"
echo "== verify checksums =="
(cd "$WORK" && sha256sum -c SHA256SUMS)
cat "$WORK/MANIFEST.txt"

if [ -e "$DEST" ]; then
  ASIDE="$DEST.pre-restore-$(date +%Y%m%d-%H%M%S)"
  echo "existing $DEST -> $ASIDE"; mv "$DEST" "$ASIDE"
fi
mkdir -p "$DEST"
cp -a "$WORK/data" "$DEST/data"
for f in .env docker-compose.yml .tunnel-token; do
  [ -f "$WORK/$f" ] && cp -p "$WORK/$f" "$DEST/$f"
done
[ -f "$DEST/.env" ] && chmod 600 "$DEST/.env"
[ -f "$DEST/.tunnel-token" ] && chmod 600 "$DEST/.tunnel-token"
cd "$DEST"

if [ -f "$WORK/backend-image.tar.gz" ]; then
  echo "== load bundled image =="; docker load < "$WORK/backend-image.tar.gz"
fi
IMG="$(grep -m1 'image:' docker-compose.yml | awk '{print $2}')"
if ! docker image inspect "$IMG" >/dev/null 2>&1; then
  echo "image $IMG not present locally; pulling GHCR latest and retagging"
  docker pull ghcr.io/25283531/penpal-backend:latest
  docker tag ghcr.io/25283531/penpal-backend:latest "$IMG"
fi

echo "== start backend (loopback 127.0.0.1:7001 only) =="
docker compose up -d
"$(dirname "$0")/verify.sh" || true
cat <<'EOF'

Next steps (manual, by design):
1. Cloudflare Tunnel connector: in the Cloudflare dashboard open
   Zero Trust > Networks > Tunnels > slowfriend-sg2, copy the install
   command and run it on THIS server yourself (token never goes through
   chat). If the pack included .tunnel-token, you may instead run:
     docker run -d --name slowfriend-tunnel --restart unless-stopped \
       cloudflare/cloudflared:latest tunnel --no-autoupdate run \
       --token "$(cat /opt/slowfriend/.tunnel-token)"
   Stop the old server's connector first so traffic moves cleanly.
2. Run ./verify.sh again; public https://api.slowfriend.app/api/v1/health
   must return ok. DNS/app need no change (Tunnel ingress unchanged).
3. Only after public health is ok, retire the old server.
EOF
