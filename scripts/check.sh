#!/usr/bin/env bash
# Local quality gates. CI also runs scripts/browser_regression.cjs separately.
# Prints the revision first so an evidence block can quote exactly what passed.
# Extra arguments go to pytest (for example `scripts/check.sh -k matching`).
# CI sets UV_RUN_FLAGS=--no-sync after `uv sync --locked`; locally uv syncs itself.
set -euo pipefail
cd "$(dirname "$0")/.."

head=$(git rev-parse --short HEAD 2>/dev/null || echo "no-git")
# Untracked files count too: a new module that is not committed was still part of what ran.
if changes=$(git status --porcelain 2>/dev/null) && [ -z "$changes" ]; then state="clean"; else state="dirty"; fi
echo "check: revision ${head} (${state} working tree)"

run="uv run ${UV_RUN_FLAGS:-}"
$run ruff check .
for script in app/static/*.js scripts/*.cjs; do node --check "$script"; done
for script in scripts/*.sh deploy/*.sh; do bash -n "$script"; done
$run pytest -q "$@"
echo "check: passed on ${head} (${state})"
