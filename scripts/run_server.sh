#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8080}"
DB="${DB:-data/clearing.db}"
exec python3 -m clearing_coop.http_server --host "$HOST" --port "$PORT" --db "$DB" "$@"
