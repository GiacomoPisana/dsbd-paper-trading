#!/usr/bin/env bash
# Locks the dependencies of every service: requirements.in -> requirements.txt, with exact
# versions and hashes. The image installs with --require-hashes, so it gets exactly these files.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
UV="${UV:-$(command -v uv || echo "$ROOT/.venv/bin/uv")}"

for input in "$ROOT"/services/*/requirements.in; do
  service_dir="$(dirname "$input")"
  echo "locking $(basename "$service_dir")"
  "$UV" pip compile "$input" \
    --output-file "$service_dir/requirements.txt" \
    --generate-hashes \
    --python-version 3.12 \
    --python-platform linux \
    --no-header --quiet
done
