#!/usr/bin/env bash
# Run on the Singapore server (43.163.99.248) as root or a docker user.
# Prereq: DNS api.slowfriend.app A -> this server, DNS-only (grey cloud).
set -euo pipefail
cd "$(dirname "$0")"
echo "== existing containers (must stay untouched) =="
docker ps --format '{{.Names}} {{.Ports}}' || true
echo "== ports 80/443/7001 =="
ss -tlnp | grep -E ':(80|443|7001) ' || true
mkdir -p data
docker compose pull
docker compose up -d
for i in $(seq 1 30); do
  if curl -sf http://127.0.0.1:7001/health >/dev/null 2>&1 || curl -sf http://127.0.0.1:7001/api/v1/health >/dev/null 2>&1; then
    echo "backend up on 127.0.0.1:7001"; break
  fi
  sleep 2
done
curl -s http://127.0.0.1:7001/api/v1/characters | head -c 400; echo
echo "Next: add Caddyfile.snippet to Caddy and reload, or if 80/443 are"
echo "free run: docker compose -f docker-compose.yml -f docker-compose.caddy.yml up -d"
echo "Then set LLM keys + SMTP in https://api.slowfriend.app/admin"
