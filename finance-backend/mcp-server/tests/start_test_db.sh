#!/usr/bin/env bash
# Start a throwaway Supabase Postgres with every migration applied.
# Holds only invented data; tests/conftest.py starts it and removes it.
set -euo pipefail

NAME="${MCP_TEST_DB_NAME:-pocketlens-mcp-test-db}"
PORT="${MCP_TEST_DB_PORT:-55432}"
IMAGE="supabase/postgres:17.6.1.136"
MIGRATIONS="$(cd "$(dirname "$0")/../../supabase/migrations" && pwd)"

docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --rm --name "$NAME" -e POSTGRES_PASSWORD=test-only \
  -p "127.0.0.1:${PORT}:5432" "$IMAGE" >/dev/null

# The image restarts Postgres once during setup, so wait for the TCP listener.
for _ in $(seq 1 90); do
  if docker exec -e PGPASSWORD=test-only "$NAME" \
    psql -h 127.0.0.1 -U postgres -d postgres -Atc 'select 1' >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
[ "${ready:-}" = 1 ] || { echo "test database did not start" >&2; exit 1; }

for file in "$MIGRATIONS"/*.sql; do
  docker exec -i -e PGPASSWORD=test-only "$NAME" \
    psql -q -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 --single-transaction \
    <"$file" >/dev/null || { echo "failed: $(basename "$file")" >&2; exit 1; }
done
