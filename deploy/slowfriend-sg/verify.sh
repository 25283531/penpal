#!/usr/bin/env bash
# Post-migration health verification. Usage: ./verify.sh [public_base_url]
set -uo pipefail
BASE="${1:-https://api.slowfriend.app}"
fail=0
check() { # name url expect
  code="$(curl -s -o /tmp/sf-verify-body -w '%{http_code}' --max-time 15 "$2" || echo 000)"
  if [ "$code" = "$3" ]; then echo "OK   $1 ($code)"; else echo "FAIL $1 ($code, want $3)"; fail=1; fi
}
echo "== local backend =="
check "local health"  "http://127.0.0.1:7001/api/v1/health" 200
grep -q '"status":"ok"' /tmp/sf-verify-body && echo "OK   health status ok" || { echo "FAIL health body"; fail=1; }
docker ps --filter name=slowfriend-api --format '{{.Names}} {{.Status}}'
echo "== public via Tunnel =="
check "public health" "$BASE/api/v1/health" 200
check "public admin"  "$BASE/admin" 200
check "public avatar" "$BASE/static/photos/US01/avatar.jpg" 200
check "life photo unsigned must be 403" "$BASE/static/photos/US01/life1.jpg" 403
[ "$fail" = 0 ] && echo "ALL CHECKS PASSED" || echo "SOME CHECKS FAILED (tunnel connector installed?)"
exit "$fail"
