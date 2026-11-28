#!/usr/bin/env bash
# Generates the Python gRPC code from proto/ into the given directory (default: gen/).
# The generated code is not committed: each image generates it when it is built.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:-$ROOT/gen}"
PYTHON="${PYTHON:-python3}"

# money.proto ships with googleapis-common-protos
GOOGLE_PROTOS="$("$PYTHON" -c 'import os, google.type.money_pb2 as m; print(os.path.dirname(os.path.dirname(os.path.dirname(m.__file__))))')"

mkdir -p "$OUT"
"$PYTHON" -m grpc_tools.protoc \
  -I "$ROOT/proto" -I "$GOOGLE_PROTOS" \
  --python_out="$OUT" --pyi_out="$OUT" --grpc_python_out="$OUT" \
  $(cd "$ROOT/proto" && find . -name '*.proto' | sed 's|^\./||')
echo "generated gRPC code in $OUT"
