#!/usr/bin/env bash
# Regression suite for reviewer_run.py (owned stdin + parent-owned deadline for
# external reviewers, issue #296); the cases live in test-reviewer_run.py. Exit
# status is the suite's, unmasked.
set -eu
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
command -v python3 >/dev/null 2>&1 || { echo "SKIP: python3 is required by reviewer_run.py" >&2; exit 0; }
python3 "$root/hooks/test-reviewer_run.py" || { echo "FAIL reviewer-run suite" >&2; exit 1; }
echo "OK: all reviewer-run tests passed"
