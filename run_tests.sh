#!/usr/bin/env bash
# Run every suite. Offline suites first, live probe last (network).
set -uo pipefail
cd "$(dirname "$0")"

pass=0
fail=0
failed_suites=()

for f in tests/test_*.py; do
  [ -f "$f" ] || continue
  echo "=== $f"
  if python3 "$f"; then
    out=$(python3 "$f" 2>&1 | grep -E "^PASS" | tail -1)
    echo "  -> ${out:-ok}"
  else
    fail=$((fail+1))
    failed_suites+=("$f")
  fi
done

echo
echo "=================================================="
if [ ${#failed_suites[@]} -eq 0 ]; then
  echo "ALL SUITES PASSED"
  exit 0
else
  echo "FAILED: ${failed_suites[*]}"
  exit 1
fi
