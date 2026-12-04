#!/usr/bin/env bash
# Runs the tests of the chassis and of the services, each service in its own virtual environment
# with its own locked dependencies: services/<name>/.venv, created on the first run.
# Used as it is by the CI. Needs Python 3.12 and Docker (the tests start PostgreSQL containers).
#
#   ./scripts/test.sh                    # chassis and every service
#   ./scripts/test.sh orders portfolio   # only these
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON="${PYTHON:-python3.12}"
command -v "$PYTHON" >/dev/null || PYTHON=python3

export GRPC_VERBOSITY=ERROR  # the C core of gRPC logs connection events at INFO: noise here

SERVICES=("$@")
[ ${#SERVICES[@]} -gt 0 ] || SERVICES=(chassis users market-data portfolio orders)

# The environment of a service: its locked test dependencies (hashes checked), the chassis without
# its own dependencies (the service's lock already has them), and grpcio-tools where gRPC is used.
venv() {
  local service="$1" dir="$ROOT/services/$1"
  if [ ! -x "$dir/.venv/bin/python" ]; then
    echo "--- creating the environment of $service" >&2
    "$PYTHON" -m venv "$dir/.venv" >&2
    local extra=()
    [ -f "$dir/requirements-build.txt" ] && extra=(-r "$dir/requirements-build.txt")
    "$dir/.venv/bin/pip" install --quiet --disable-pip-version-check --require-hashes \
      -r "$dir/requirements-dev.txt" "${extra[@]}" >&2
    "$dir/.venv/bin/pip" install --quiet --disable-pip-version-check --no-deps -e "$ROOT/libs/chassis" >&2
  fi
  echo "$dir/.venv/bin/python"
}

# The gRPC code is generated, not committed: once, with the tools of a service that has them.
if [ ! -d "$ROOT/gen/papertrading" ]; then
  PYTHON="$(venv portfolio)" "$ROOT/scripts/gen-proto.sh"
fi

failed=()
for service in "${SERVICES[@]}"; do
  echo "=== $service"
  if [ "$service" = chassis ]; then
    # The chassis is tested in the environment of portfolio, which has all its optional extras.
    python="$(venv portfolio)"
    (cd "$ROOT/libs/chassis" && "$python" -m pytest -q) || failed+=("$service")
  else
    python="$(venv "$service")"
    (cd "$ROOT/services/$service" && "$python" -m pytest -q) || failed+=("$service")
  fi
done

if [ ${#failed[@]} -gt 0 ]; then
  echo "FAILED: ${failed[*]}"
  exit 1
fi
echo "all tests passed: ${SERVICES[*]}"
