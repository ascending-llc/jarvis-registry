#!/usr/bin/env bash
# Fails non-zero when a Terraform JSON plan (from `terraform show -json <plan>`)
# deletes or replaces any managed resource.
#
# Usage:
#   plan-destroy-guard.sh <plan-json-path>

set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 <plan-json-path>" >&2
  exit 2
fi

plan_json="$1"

if [[ ! -r "$plan_json" ]]; then
  echo "Destroy guard error: plan JSON file not readable: $plan_json" >&2
  exit 2
fi

if ! command -v jq >/dev/null 2>&1; then
  echo "Destroy guard error: jq is required but not installed." >&2
  exit 2
fi

offending="$(
  jq -r '
    (.resource_changes // [])[]
    | select((.change.actions // []) | any(. == "delete"))
    | "\(.address) (\(.change.actions | join(",")))"
  ' "$plan_json"
)"

if [[ -n "$offending" ]]; then
  {
    echo "Destroy guard failed: the Terraform plan would delete or replace the following resources:"
    while IFS= read -r line; do
      echo "  - $line"
    done <<< "$offending"
    echo "Re-run with allow_destroy=true only if these deletions/replacements are intentional."
  } >&2
  exit 1
fi

echo "Destroy guard passed: no resource deletions or replacements in plan."
