#!/usr/bin/env bash
# Smoke test a gateway deployment: liveness, then readiness (GitHub App can authenticate).
# usage: scripts/smoke.sh https://deployment-url [expected-commit]
set -euo pipefail
url="${1%/}"
for i in $(seq 1 10); do
  if body=$(curl -fsS --max-time 10 "$url/health"); then break; fi
  [ "$i" = 10 ] && { echo "health check failed: $url"; exit 1; }
  sleep 3
done
echo "health: $body"
if [ -n "${2:-}" ] && ! grep -q "\"commit\":\"${2:0:7}\"" <<<"$body"; then
  echo "unexpected version (wanted ${2:0:7})"; exit 1
fi
ready=$(curl -sS --max-time 15 -o /tmp/ready.json -w '%{http_code}' "$url/ready")
echo "ready: $ready $(cat /tmp/ready.json)"
[ "$ready" = 200 ]
