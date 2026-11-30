#!/usr/bin/env bash
# Creates the secrets the stack needs under secrets/ (never committed).
# Existing files are kept, so running it again never changes a password a database already uses.
#
#   TWELVE_DATA_API_KEY=<your key> ./scripts/generate-secrets.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DIR="$ROOT/secrets"
mkdir -p "$DIR"
chmod 700 "$DIR"

create() {  # create <file> <command producing the content>
  local name="$1"; shift
  local file="$DIR/$name"
  if [[ -s "$file" ]]; then echo "kept     $name"; return; fi
  "$@" > "$file"
  # Readable by the unprivileged user inside the containers; the directory stays private on the host.
  chmod 644 "$file"
  echo "created  $name"
}

random_secret() { openssl rand -hex 32; }

for db in users market_data portfolio orders; do
  create "${db}_db_password" random_secret
done

# Key pair of the users service: it signs the tokens, the other services verify them.
if [[ ! -s "$DIR/jwt_private_key.pem" ]]; then
  openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out "$DIR/jwt_private_key.pem" 2>/dev/null
  openssl pkey -in "$DIR/jwt_private_key.pem" -pubout -out "$DIR/jwt_public_key.pem"
  chmod 644 "$DIR/jwt_private_key.pem" "$DIR/jwt_public_key.pem"
  echo "created  jwt_private_key.pem, jwt_public_key.pem"
else
  echo "kept     jwt_private_key.pem, jwt_public_key.pem"
fi

# Client credentials of the services that call others on their own behalf.
for client in orders market_data portfolio; do
  create "${client}_client_secret" random_secret
done
# The registry users checks them against: one "client_id:secret" per line.
service_clients() {
  for client in orders market_data portfolio; do
    echo "${client//_/-}:$(cat "$DIR/${client}_client_secret")"
  done
}
rm -f "$DIR/service_clients"
create service_clients service_clients

if [[ -s "$DIR/twelve_data_api_key" ]]; then
  echo "kept     twelve_data_api_key"
elif [[ -n "${TWELVE_DATA_API_KEY:-}" ]]; then
  create twelve_data_api_key printf '%s' "$TWELVE_DATA_API_KEY"
else
  # An empty key lets the stack start: market-data reports "check the API key" until it is set.
  : > "$DIR/twelve_data_api_key"
  chmod 644 "$DIR/twelve_data_api_key"
  echo "EMPTY    twelve_data_api_key: run again with TWELVE_DATA_API_KEY=<key> to set it" >&2
fi
