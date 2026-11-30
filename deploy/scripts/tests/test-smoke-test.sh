#!/usr/bin/env bash
# Offline mock HTTP tests for deploy/scripts/smoke-test.sh.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SMOKE="${SCRIPT_DIR}/../smoke-test.sh"

if ! command -v python3 >/dev/null 2>&1; then
  echo "SKIP: python3 not found; skipping smoke-test mock HTTP tests."
  exit 0
fi

tmp_dir="$(mktemp -d)"
server_pid=""
cleanup() {
  if [[ -n "$server_pid" ]]; then
    kill "$server_pid" >/dev/null 2>&1 || true
    wait "$server_pid" >/dev/null 2>&1 || true
  fi
  rm -rf "$tmp_dir"
}
trap cleanup EXIT

start_mock_server() {
  local mode="$1"
  if [[ -n "$server_pid" ]]; then
    kill "$server_pid" >/dev/null 2>&1 || true
    wait "$server_pid" >/dev/null 2>&1 || true
    server_pid=""
  fi

  local port_file="${tmp_dir}/port"
  rm -f "$port_file"

  python3 - "$mode" "$port_file" <<'PY' >/dev/null 2>&1 &
import http.server
import json
import sys

mode = sys.argv[1]
port_file = sys.argv[2]

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.path == "/gateway/":
            if mode == "fail-frontend":
                self.send_response(503)
                self.end_headers()
                self.wfile.write(b"unavailable")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html>Jarvis Registry</html>")
            return

        if self.path == "/gateway/api/auth/config":
            if mode == "fail-backend":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True}).encode())
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"auth_server_url": "https://registry.example.com/auth"}).encode())
            return

        if self.path == "/.well-known/openid-configuration":
            if mode == "fail-oidc":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"issuer": ""}).encode())
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"issuer": "https://registry.example.com"}).encode())
            return

        self.send_response(404)
        self.end_headers()

server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
with open(port_file, "w", encoding="utf-8") as fh:
    fh.write(str(server.server_address[1]))
server.serve_forever()
PY
  server_pid=$!

  local _
  for _ in $(seq 1 50); do
    if [[ -s "$port_file" ]]; then
      mock_port="$(cat "$port_file")"
      return 0
    fi
    sleep 0.1
  done
  echo "Mock HTTP server failed to start" >&2
  exit 1
}

passed=0
failed=0

run_pass_case() {
  local name="$1"
  shift
  local output=""
  if output="$("$SMOKE" "$@" 2>&1)"; then
    echo "PASS: ${name}"
    passed=$((passed + 1))
  else
    echo "FAIL: ${name} — expected exit 0" >&2
    echo "  output: ${output}" >&2
    failed=$((failed + 1))
  fi
}

run_fail_case() {
  local name="$1"
  local expected_check="$2"
  shift 2
  local output=""
  local rc=0
  output="$("$SMOKE" "$@" 2>&1)" || rc=$?
  if [[ "$rc" -eq 0 ]]; then
    echo "FAIL: ${name} — expected non-zero exit" >&2
    failed=$((failed + 1))
    return
  fi
  if [[ "$output" != *"$expected_check"* ]]; then
    echo "FAIL: ${name} — output did not name failing check '${expected_check}'" >&2
    echo "  output: ${output}" >&2
    failed=$((failed + 1))
    return
  fi
  echo "PASS: ${name}"
  passed=$((passed + 1))
}

mock_port=""

start_mock_server healthy
run_pass_case "healthy server passes" "http://127.0.0.1:${mock_port}" --timeout 3 --interval 1
run_pass_case "healthy server with --connect-to passes" "http://e2e.example.test:${mock_port}" --connect-to 127.0.0.1 --timeout 3 --interval 1

start_mock_server fail-frontend
run_fail_case "failing frontend fails and names check" "frontend" "http://127.0.0.1:${mock_port}" --timeout 1 --interval 1

start_mock_server fail-backend
run_fail_case "missing auth_server_url field fails and names check" "backend-auth-config" "http://127.0.0.1:${mock_port}" --timeout 1 --interval 1

start_mock_server fail-oidc
run_fail_case "empty issuer fails and names check" "auth-oidc-discovery" "http://127.0.0.1:${mock_port}" --timeout 1 --interval 1

echo ""
echo "smoke-test tests: ${passed} passed, ${failed} failed"

if [[ "$failed" -ne 0 ]]; then
  exit 1
fi
