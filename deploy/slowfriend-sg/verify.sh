#!/usr/bin/env bash
# Post-migration / post-deploy health verification.
# Usage: ./verify.sh [public_base_url]
#   EXPECTED_BUILD_SHA=<commit sha> ./verify.sh
#     additionally require health build_sha to equal it (the
#     pinned IMAGE_TAG); without it, build_sha is only reported.
set -uo pipefail
BASE="${1:-https://api.slowfriend.app}"
BODY="$(mktemp)"; trap 'rm -f "$BODY"' EXIT
fail=0
check() { # name url expect
  code="$(curl -s -o "$BODY" -w '%{http_code}' --max-time 15 "$2" || true)"
  code="${code:-000}"
  if [ "$code" = "$3" ]; then echo "OK   $1 ($code)"; else echo "FAIL $1 ($code, want $3)"; fail=1; fi
}
echo "== local backend =="
check "local health"  "http://127.0.0.1:7001/api/v1/health" 200
# FastAPI JSON may or may not contain spaces after ':'.
if grep -Eq '"status": ?"ok"' "$BODY"; then
  echo "OK   health status ok"
else
  echo "FAIL health body"; fail=1
fi
BUILD_SHA="$(sed -n 's/.*"build_sha": *"\([^"]*\)".*/\1/p' "$BODY" | head -n1)"
echo "     build_sha=${BUILD_SHA:-<missing>}"
if [ -n "${EXPECTED_BUILD_SHA:-}" ]; then
  if [ "$BUILD_SHA" = "$EXPECTED_BUILD_SHA" ]; then
    echo "OK   build_sha matches pinned IMAGE_TAG"
  else
    echo "FAIL build_sha != EXPECTED_BUILD_SHA ($EXPECTED_BUILD_SHA)"; fail=1
  fi
elif [ -z "$BUILD_SHA" ] || [ "$BUILD_SHA" = "unknown" ] || [ "$BUILD_SHA" = "latest" ]; then
  echo "WARN build_sha is not a pinned sha (set IMAGE_TAG=<sha> in .env)"
fi
docker ps --filter name=slowfriend-api --format '{{.Names}} {{.Status}}' || true
echo "== public via Tunnel =="
check "public health" "$BASE/api/v1/health" 200
check "public admin"  "$BASE/admin" 200
check "public avatar" "$BASE/static/photos/US01/avatar.jpg" 200
check "life photo unsigned must be 403" "$BASE/static/photos/US01/life1.jpg" 403
[ "$fail" = 0 ] && echo "ALL CHECKS PASSED" || echo "SOME CHECKS FAILED (tunnel connector installed?)"
exit "$fail"
