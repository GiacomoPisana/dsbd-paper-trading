#!/usr/bin/env bash
# Locks the dependencies of every service: requirements*.in -> requirements*.txt, with exact
# versions and hashes. The image installs with --require-hashes, so it gets exactly these files.
# requirements.in comes first: requirements-build.in and requirements-dev.in are constrained to its lock.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
UV="${UV:-$(command -v uv || echo "$ROOT/.venv/bin/uv")}"

for input in "$ROOT"/services/*/requirements.in "$ROOT"/services/*/requirements-build.in "$ROOT"/services/*/requirements-dev.in; do
  [ -e "$input" ] || continue
  service_dir="$(dirname "$input")"
  output="$service_dir/$(basename "$input" .in).txt"
  echo "locking $(basename "$service_dir")/$(basename "$output")"
  (cd "$service_dir" && "$UV" pip compile "$(basename "$input")" \
    --output-file "$output" \
    --generate-hashes \
    --python-version 3.12 \
    --python-platform linux \
    --no-header --quiet)
done
