#!/usr/bin/env bash
# Dependency-free (curl + jq) smoke test for a deployed Jarvis Registry.
#
# Usage:
#   smoke-test.sh <base_url> [--connect-to <alb-hostname>] [--timeout <seconds>] [--interval <seconds>]
#
# Checks (retried until timeout, default 600s):
#   1. GET <base_url>/gateway/                           -> HTTP 200
#   2. GET <base_url>/gateway/api/auth/config            -> HTTP 200 with non-empty JSON .auth_server_url
#   3. GET <base_url>/.well-known/openid-configuration   -> HTTP 200 with non-empty JSON .issuer

set -euo pipefail

usage() {
  echo "Usage: $0 <base_url> [--connect-to <alb-hostname>] [--timeout <seconds>] [--interval <seconds>]" >&2
  exit 2
}

if [[ $# -lt 1 ]]; then
  usage
fi

base_url=""
connect_to=""
timeout_seconds=600
interval_seconds=10

while [[ $# -gt 0 ]]; do
  case "$1" in
    --connect-to)
      [[ $# -ge 2 ]] || usage
      connect_to="$2"
      shift 2
      ;;
    --timeout)
      [[ $# -ge 2 ]] || usage
      timeout_seconds="$2"
      shift 2
      ;;
    --interval)
      [[ $# -ge 2 ]] || usage
      interval_seconds="$2"
      shift 2
      ;;
    -h|--help)
      usage
      ;;
    -*)
      echo "Unknown option: $1" >&2
      usage
      ;;
    *)
      if [[ -n "$base_url" ]]; then
        echo "Unexpected positional argument: $1" >&2
        usage
      fi
      base_url="$1"
      shift
      ;;
  esac
done

if [[ -z "$base_url" ]]; then
  usage
fi

if ! [[ "$timeout_seconds" =~ ^[0-9]+$ ]] || ! [[ "$interval_seconds" =~ ^[0-9]+$ ]] || [[ "$interval_seconds" -lt 1 ]]; then
  echo "Smoke test error: --timeout (>=0) and --interval (>=1) must be integers." >&2
  exit 2
fi

for bin in curl jq; do
  if ! command -v "$bin" >/dev/null 2>&1; then
    echo "Smoke test error: $bin is required but not installed." >&2
    exit 2
  fi
done

base_url="${base_url%/}"

if [[ "$base_url" =~ ^(https?)://([^/:]+)(:([0-9]+))?(/.*)?$ ]]; then
  scheme="${BASH_REMATCH[1]}"
  host="${BASH_REMATCH[2]}"
  port="${BASH_REMATCH[4]}"
  if [[ -z "$port" ]]; then
    if [[ "$scheme" == "https" ]]; then
      port="443"
    else
      port="80"
    fi
  fi
else
  echo "Smoke test error: base_url must start with http:// or https:// (got: $base_url)" >&2
  exit 2
fi

curl_args=(-sS --connect-timeout 10 --max-time 15)
if [[ -n "$connect_to" ]]; then
  curl_args+=(--connect-to "${host}:${port}:${connect_to}:${port}" -k)
fi

body_file="$(mktemp)"
cleanup() {
  rm -f "$body_file"
}
trap cleanup EXIT

deadline=$(( $(date +%s) + timeout_seconds ))

run_check() {
  local name="$1"
  local path="$2"
  local jq_filter="${3:-}"
  local url="${base_url}${path}"
  local last_reason="no response"

  echo "Checking ${name}: GET ${url}"

  while true; do
    : > "$body_file"
    local http_code=""
    local curl_rc=0
    http_code="$(curl "${curl_args[@]}" -o "$body_file" -w '%{http_code}' "$url" 2>/dev/null)" || curl_rc=$?

    if [[ "$curl_rc" -ne 0 ]]; then
      last_reason="curl failed with exit code ${curl_rc}"
    elif [[ "$http_code" != "200" ]]; then
      last_reason="HTTP ${http_code}"
    elif [[ -n "$jq_filter" ]]; then
      if jq -e "$jq_filter" "$body_file" >/dev/null 2>&1; then
        echo "PASS: ${name} (HTTP 200)"
        return 0
      else
        last_reason="HTTP 200 but response JSON failed assertion (${jq_filter})"
      fi
    else
      echo "PASS: ${name} (HTTP 200)"
      return 0
    fi

    local now
    now="$(date +%s)"
    if (( now >= deadline )); then
      echo "FAIL: smoke check '${name}' (${url}) did not pass within ${timeout_seconds}s — last result: ${last_reason}" >&2
      return 1
    fi

    local remaining=$(( deadline - now ))
    local sleep_for="$interval_seconds"
    if (( remaining < sleep_for )); then
      sleep_for="$remaining"
    fi
    echo "  Retrying ${name} in ${sleep_for}s (${last_reason})..."
    sleep "$sleep_for"
  done
}

run_check "frontend" "/gateway/"
run_check "backend-auth-config" "/gateway/api/auth/config" 'type == "object" and (.auth_server_url | type == "string" and length > 0)'
run_check "auth-oidc-discovery" "/.well-known/openid-configuration" 'type == "object" and (.issuer | type == "string" and length > 0)'

echo "All Registry smoke checks passed."
