#!/usr/bin/env bash
# Fixture tests for deploy/scripts/plan-destroy-guard.sh.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GUARD="${SCRIPT_DIR}/../plan-destroy-guard.sh"
FIXTURES="${SCRIPT_DIR}/fixtures"

passed=0
failed=0

assert_pass() {
  local name="$1"
  local fixture="$2"
  local output
  if output="$("$GUARD" "$fixture" 2>&1)"; then
    echo "PASS: ${name}"
    passed=$((passed + 1))
  else
    echo "FAIL: ${name} — expected exit 0, got non-zero" >&2
    echo "  output: ${output}" >&2
    failed=$((failed + 1))
  fi
}

assert_fail_with_address() {
  local name="$1"
  local fixture="$2"
  local expected_address="$3"
  local output=""
  local rc=0
  output="$("$GUARD" "$fixture" 2>&1)" || rc=$?

  if [[ "$rc" -eq 0 ]]; then
    echo "FAIL: ${name} — expected non-zero exit, got 0" >&2
    echo "  output: ${output}" >&2
    failed=$((failed + 1))
    return
  fi

  if [[ -n "$expected_address" && "$output" != *"$expected_address"* ]]; then
    echo "FAIL: ${name} — output did not mention expected address '${expected_address}'" >&2
    echo "  output: ${output}" >&2
    failed=$((failed + 1))
    return
  fi

  echo "PASS: ${name}"
  passed=$((passed + 1))
}

assert_fail_with_address \
  "delete-only fails and names secret" \
  "${FIXTURES}/delete-only.json" \
  "module.registry.aws_secretsmanager_secret.registry"

assert_fail_with_address \
  "replace (delete,create) fails and names policy" \
  "${FIXTURES}/replace.json" \
  "module.registry.aws_iam_policy.registry"

assert_fail_with_address \
  "replace (create,delete) fails and names role" \
  "${FIXTURES}/replace-create-before-destroy.json" \
  "module.registry.aws_iam_role.registry"

assert_pass "import-only passes" "${FIXTURES}/import-only.json"
assert_pass "forget-only passes" "${FIXTURES}/forget-only.json"
assert_pass "no-change passes" "${FIXTURES}/no-change.json"

tmp_dir="$(mktemp -d)"
cleanup() {
  rm -rf "$tmp_dir"
}
trap cleanup EXIT

echo '{"format_version": "1.2"}' > "${tmp_dir}/empty.json"
assert_pass "missing resource_changes passes" "${tmp_dir}/empty.json"

echo '{"format_version": "1.2", "resource_changes": null}' > "${tmp_dir}/null-changes.json"
assert_pass "null resource_changes passes" "${tmp_dir}/null-changes.json"

echo '{not-valid-json' > "${tmp_dir}/malformed.json"
assert_fail_with_address "malformed JSON fails loudly" "${tmp_dir}/malformed.json" ""

assert_fail_with_address "missing file fails loudly" "${tmp_dir}/does-not-exist.json" ""

echo ""
echo "plan-destroy-guard tests: ${passed} passed, ${failed} failed"

if [[ "$failed" -ne 0 ]]; then
  exit 1
fi
