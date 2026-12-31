#!/usr/bin/env bash
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:19999}"
TIMEOUT="${SMOKE_TIMEOUT:-180}"

http() {
  curl -fsS --noproxy '*' --max-time 60 "$@"
}

# 1. Wait until the API is ready and can reach the database.
deadline=$((SECONDS + TIMEOUT))
until http "$BASE_URL/ready" >/dev/null 2>&1; do
  if (( SECONDS >= deadline )); then
    echo "FAIL: API not ready after ${TIMEOUT}s" >&2
    exit 1
  fi
  sleep 2
done
echo "OK: API is ready"

# 2. Submit a run.
run_id=$(http -X POST "$BASE_URL/api/v1/runs" \
  -H 'content-type: application/json' \
  -d '{"input":"请直接回答什么是幂等性？"}' | jq -er .run_id)
echo "OK: submitted $run_id"

# 3. Wait for the worker to finish the run.
deadline=$((SECONDS + TIMEOUT))
while (( SECONDS < deadline )); do
  body=$(http "$BASE_URL/api/v1/runs/$run_id")
  status=$(jq -er .status <<<"$body")
  case "$status" in
    SUCCEEDED)
      echo "OK: run succeeded"
      exit 0
      ;;
    PENDING | RUNNING)
      sleep 2
      ;;
    *)
      echo "FAIL: run ended with $status" >&2
      echo "$body" >&2
      exit 1
      ;;
  esac
done

echo "FAIL: run did not finish within ${TIMEOUT}s (last status: ${status:-unknown})" >&2
exit 1