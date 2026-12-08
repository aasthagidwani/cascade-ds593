#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

echo "=== clean start ==="
docker compose down -v >/dev/null 2>&1 || true
docker compose up -d --build >/dev/null

for port in 8000 8001 8002 8003; do
  for i in $(seq 1 60); do
    if curl -fsS "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
      break
    fi
    sleep 1
    if [ "$i" -eq 60 ]; then
      echo "FAIL: service on port ${port} did not become healthy"
      exit 1
    fi
  done
done

echo "=== running smoke.sh ==="
bash "$ROOT_DIR/scripts/smoke.sh"

echo "=== running test_sharing.sh ==="
bash "$ROOT_DIR/scripts/test_sharing.sh"

echo "=== running test_offline.sh ==="
bash "$ROOT_DIR/scripts/test_offline.sh"

echo "=== running test_purge.sh ==="
bash "$ROOT_DIR/scripts/test_purge.sh"

echo "=== running test_delete.sh ==="
bash "$ROOT_DIR/scripts/test_delete.sh"

echo "=== running test_catchup.sh ==="
bash "$ROOT_DIR/scripts/test_catchup.sh"

echo "=== running test_profile_race.py ==="
python3 "$ROOT_DIR/scripts/test_profile_race.py"

echo "PASS: all regression checks passed"
