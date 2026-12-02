#!/usr/bin/env bash
# Check a deployed intervals-icu-mcp URL: /health answers {"status":"ok"} and an
# unauthenticated POST /mcp is refused with 401. Exits non-zero on either miss.
#
# Usage: ./deploy/cloud-run/check.sh https://intervals-mcp-123456789.us-central1.run.app
set -euo pipefail

url="${1:?Pass the service URL}"
url="${url%/}"

# A new revision may be starting from zero, so allow a few tries.
health=""
for _ in 1 2 3 4 5 6; do
  health="$(curl -sS -m 20 "${url}/health" 2>/dev/null || true)"
  case "$health" in *'"status"'*'"ok"'*) break ;; esac
  sleep 5
done
case "$health" in
  *'"status"'*'"ok"'*) echo "/health ok" ;;
  *) echo "/health did not answer ok: ${health:-no response}" >&2; exit 1 ;;
esac

code="$(curl -sS -m 20 -o /dev/null -w '%{http_code}' -X POST "${url}/mcp" || true)"
if [ "$code" = "401" ]; then
  echo "/mcp requires sign-in (401)"
else
  echo "/mcp returned ${code}, expected 401: sign-in may not be enforced" >&2
  exit 1
fi
