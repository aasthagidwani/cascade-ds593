#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

pass() {
  echo "PASS: $1"
}

fail() {
  echo "FAIL: $1"
  exit 1
}

check_equals() {
  local name="$1"
  local expected="$2"
  local actual="$3"

  if [ "$actual" = "$expected" ]; then
    pass "$name"
  else
    fail "$name (expected '$expected', got '$actual')"
  fi
}

wait_for_health() {
  local port="$1"
  local name="$2"

  for i in $(seq 1 60); do
    if curl -fsS "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done

  fail "$name health did not become ready within 60 seconds"
}

wait_for_health 8000 "shop"
wait_for_health 8001 "delivery"
wait_for_health 8002 "coordinator"
wait_for_health 8003 "marketing"

# Create a user and a simple order to confirm the app and database path are working.
USER_ID=1001
ORDER_ID=1001

CREATE_USER_RESPONSE=$(curl -sS -X POST http://127.0.0.1:8000/users -H 'Content-Type: application/json' -d "{\"user_id\":${USER_ID},\"name\":\"User${USER_ID}\"}")
CREATE_USER_OK=$(printf '%s' "$CREATE_USER_RESPONSE" | grep -q '"user_id":1001' && echo yes || echo no)
check_equals "user creation" "yes" "$CREATE_USER_OK"

CREATE_ORDER_RESPONSE=$(curl -sS -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' -d "{\"order_id\":${ORDER_ID},\"user_id\":${USER_ID},\"product\":\"demo\",\"address\":\"1 Demo St\"}")
CREATE_ORDER_OK=$(printf '%s' "$CREATE_ORDER_RESPONSE" | grep -q '"order_id":1001' && echo yes || echo no)
check_equals "order creation" "yes" "$CREATE_ORDER_OK"

ORDER_ROW_COUNT=$(docker compose exec -T shop-db psql -U cascade -d shop -Atqc "SELECT COUNT(*) FROM orders WHERE order_id = ${ORDER_ID};")
check_equals "shop order row count" "1" "$ORDER_ROW_COUNT"

SHOP_OWNER_COUNT=$(docker compose exec -T shop-db psql -U cascade -d shop -Atqc "SELECT COUNT(*) FROM order_owners WHERE order_id = ${ORDER_ID} AND user_id = ${USER_ID};")
check_equals "shop owner row" "1" "$SHOP_OWNER_COUNT"

# The shared data should reach marketing through the outbox path.
for i in $(seq 1 60); do
  PURCHASES=$(curl -fsS http://127.0.0.1:8003/purchases 2>/dev/null || true)
  if printf '%s' "$PURCHASES" | grep -q '"purchase_id":1001'; then
    break
  fi
  sleep 1
  if [ "$i" -eq 60 ]; then
    fail "marketing purchase arrival did not occur within 60 seconds"
  fi
done

MARKETING_COUNT=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM purchases WHERE purchase_id = ${ORDER_ID};")
check_equals "marketing purchase row count" "1" "$MARKETING_COUNT"

echo "PASS: smoke test completed"
