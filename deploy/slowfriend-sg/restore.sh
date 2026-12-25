#!/usr/bin/env bash
# Slowfriend one-click restore on a NEW server.
# Usage: ./restore.sh <slowfriend-backup-YYYYMMDD-HHMMSS.tar.gz> [DEST_DIR]
#   DEST_DIR default /opt/slowfriend
# Prereq: docker + compose plugin installed. Existing DEST is moved aside
# to DEST.pre-restore-<stamp>, never deleted.
#
# DELETION TOMBSTONES — read before restoring an old pack:
# The pack's data/ contains the LOCAL tombstone ledger/mirror
# (memory_tombstones.jsonl + checkpoint/highwater). That local
# copy is NOT authoritative and must not be treated as restored
# truth: deletions committed after the backup was taken live in
# the remote independent store (R2 tombstone bucket), and
# restoring an old DB + old local ledger without replaying them
# would resurrect deleted data. So, when .env configures the
# remote object store (PENPAL_TOMBSTONE_OBJECT_ENDPOINT +
# PENPAL_TOMBSTONE_OBJECT_BUCKET), this script DELETES the
# restored local ledger/mirror files (the HMAC key file stays —
# it is needed to verify records) and the backend's startup
# recovery replays tombstones from the remote store, rebuilding
# the local mirror and re-erasing anything the old DB brought
# back. When no remote store is configured, the local ledger is
# the only copy and is kept — but then an old pack CAN resurrect
# deletions made after it; do not put such a restore public
# without checking (see MIGRATION.md).
set -euo pipefail
umask 077
PACK="${1:?usage: restore.sh <backup.tar.gz> [DEST_DIR]}"
DEST="${2:-/opt/slowfriend}"
command -v docker >/dev/null || { echo "ERROR: docker not installed" >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "ERROR: docker compose plugin missing" >&2; exit 1; }
[ -f "$PACK" ] || { echo "ERROR: pack $PACK not found" >&2; exit 1; }

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
# Refuse path-traversal / absolute entries before extracting:
# a backup pack is trusted, but a swapped/corrupted one must not
# write outside the staging dir.
if tar -tzf "$PACK" | grep -Eq '(^/|(^|/)\.\.(/|$))'; then
  echo "ERROR: pack contains absolute or .. paths; refusing" >&2; exit 1
fi
tar -xzf "$PACK" -C "$WORK"
echo "== verify checksums =="
(cd "$WORK" && sha256sum -c SHA256SUMS)
cat "$WORK/MANIFEST.txt"
[ -d "$WORK/data" ] || { echo "ERROR: pack has no data/" >&2; exit 1; }

# Fail closed BEFORE touching DEST: the restored image must be
# pinned to an explicit commit sha and the crisis fallback
# region must be explicit. Empty / "latest" IMAGE_TAG used to
# warn and restore :latest anyway — a newer image against an
# older database can migrate/corrupt it. Operator override:
# IMAGE_TAG=<sha> CRISIS_REGION=<CC> ./restore.sh <pack>
# (.env inside the pack is parsed, never sourced.)
pack_env_value() { # key -> value from the pack's .env
  [ -f "$WORK/.env" ] || return 0
  sed -n "s/^$1=//p" "$WORK/.env" | tail -n1 | tr -d '"'"'"' \r'
}
IMAGE_TAG_VALUE="${IMAGE_TAG:-$(pack_env_value IMAGE_TAG)}"
if ! printf '%s' "$IMAGE_TAG_VALUE" | grep -Eq '^[0-9a-f]{7,40}$'; then
  echo "ERROR: IMAGE_TAG must be an explicit commit sha (7-40" >&2
  echo "lowercase hex), got '${IMAGE_TAG_VALUE:-<empty>}'." >&2
  echo "Refusing to restore with :latest. Re-run as:" >&2
  echo "  IMAGE_TAG=<commit sha> ./restore.sh <pack>" >&2
  exit 1
fi
CRISIS_REGION_VALUE="${CRISIS_REGION:-$(pack_env_value CRISIS_REGION)}"
if ! printf '%s' "$CRISIS_REGION_VALUE" | grep -Eq '^[A-Za-z]{2}$'; then
  echo "ERROR: CRISIS_REGION must be set explicitly (2-letter" >&2
  echo "deployment fallback region), got" >&2
  echo "'${CRISIS_REGION_VALUE:-<empty>}'." >&2
  echo "Refusing to guess which country's hotline missing-" >&2
  echo "region users get. Re-run as:" >&2
  echo "  CRISIS_REGION=<CC> ./restore.sh <pack>" >&2
  exit 1
fi
CRISIS_REGION_VALUE="$(printf '%s' "$CRISIS_REGION_VALUE" | tr '[:lower:]' '[:upper:]')"

if [ -e "$DEST" ]; then
  ASIDE="$DEST.pre-restore-$(date +%Y%m%d-%H%M%S)"
  echo "existing $DEST -> $ASIDE"; mv "$DEST" "$ASIDE"
fi
mkdir -p "$DEST"
cp -a "$WORK/data" "$DEST/data"
for f in .env docker-compose.yml .tunnel-token \
         backup.sh backup-r2.py restore.sh verify.sh MIGRATION.md; do
  [ -f "$WORK/$f" ] && cp -p "$WORK/$f" "$DEST/$f"
done
chmod +x "$DEST"/backup.sh "$DEST"/restore.sh "$DEST"/verify.sh \
         "$DEST"/backup-r2.py 2>/dev/null || true
[ -f "$DEST/.env" ] || : > "$DEST/.env"
chmod 600 "$DEST/.env"
# Persist the validated pin/region so compose (which requires
# both, no defaults) starts exactly what was checked above,
# even when they came from the operator override.
for kv in "IMAGE_TAG=$IMAGE_TAG_VALUE" \
          "CRISIS_REGION=$CRISIS_REGION_VALUE"; do
  key="${kv%%=*}"
  if grep -q "^$key=" "$DEST/.env"; then
    sed -i "s|^$key=.*|$kv|" "$DEST/.env"
  else
    printf '%s\n' "$kv" >> "$DEST/.env"
  fi
done
[ -f "$DEST/.tunnel-token" ] && chmod 600 "$DEST/.tunnel-token"

# Tombstone local ledger: do not restore it as truth when the
# remote independent store is configured (see header). .env is
# parsed, never sourced.
env_value() { # key -> value from $DEST/.env (empty if absent)
  [ -f "$DEST/.env" ] || return 0
  sed -n "s/^$1=//p" "$DEST/.env" | tail -n1 | tr -d '"'"'"' \r'
}
TOMB_ENDPOINT="$(env_value PENPAL_TOMBSTONE_OBJECT_ENDPOINT)"
TOMB_BUCKET="$(env_value PENPAL_TOMBSTONE_OBJECT_BUCKET)"
if [ -n "$TOMB_ENDPOINT" ] && [ -n "$TOMB_BUCKET" ]; then
  echo "== tombstones: remote store configured; dropping restored"
  echo "   local ledger/mirror, startup will replay from remote =="
  rm -f "$DEST/data/memory_tombstones.jsonl" \
        "$DEST/data/memory_tombstone_checkpoint.json" \
        "$DEST/data/memory_tombstone_highwater.json"
else
  echo "WARNING: no remote tombstone store in .env; keeping the"
  echo "restored local tombstone ledger. If this pack predates"
  echo "deletions, those deletions may resurrect — check before"
  echo "going public (MIGRATION.md)."
fi
cd "$DEST"

if [ -f "$WORK/backend-image.tar.gz" ]; then
  echo "== load bundled image =="; docker load < "$WORK/backend-image.tar.gz"
fi
# Pinned image: IMAGE_TAG_VALUE was validated as an explicit
# commit sha before DEST was touched (empty/latest refused).
# Pull exactly that tag — never substitute latest for a pin.
IMG="ghcr.io/25283531/penpal-backend:$IMAGE_TAG_VALUE"
if ! docker image inspect "$IMG" >/dev/null 2>&1; then
  echo "image $IMG not present locally; pulling it"
  docker pull "$IMG"
fi

echo "== start backend (loopback 127.0.0.1:7001 only) =="
docker compose up -d
# verify.sh ships in the pack / next to this script; prefer DEST's.
if [ -x "$DEST/verify.sh" ]; then "$DEST/verify.sh" || true
elif [ -x "$(dirname "$0")/verify.sh" ]; then "$(dirname "$0")/verify.sh" || true; fi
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
   must return ok and its build_sha must match the pinned
   IMAGE_TAG in .env. DNS/app need no change (Tunnel ingress
   unchanged). Confirm startup tombstone replay from the remote
   store succeeded in `docker logs slowfriend-api` before
   opening traffic — a hard block there means manual recovery,
   not a retry loop.
3. Only after public health is ok, retire the old server.
   Delete the plaintext pack from this server once restored.
EOF
