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

# Create a user whose data is owned by only one person; deleting the user should purge all queued outbox rows.
USER_ID=32
ORDER_ID=3200

docker compose stop delivery marketing >/dev/null 2>&1 || true

curl -sS -X POST http://127.0.0.1:8000/users -H 'Content-Type: application/json' -d "{\"user_id\":${USER_ID},\"name\":\"Mia\"}" >/dev/null
curl -sS -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' -d "{\"order_id\":${ORDER_ID},\"user_id\":${USER_ID},\"product\":\"chair\",\"address\":\"32 Elm St\"}" >/dev/null

OUTBOX_PENDING=$(docker compose exec -T shop-db psql -U cascade -d shop -Atqc "SELECT COUNT(*) FROM outbox WHERE payload->>'order_id' = '${ORDER_ID}' AND status = 'pending';")
check_equals "pending outbox rows before purge" "2" "$OUTBOX_PENDING"

DELETE_RESPONSE=$(curl -sS -X DELETE "http://127.0.0.1:8000/users/${USER_ID}")
DELETE_OK=$(printf '%s' "$DELETE_RESPONSE" | grep -q '"users_deleted":1' && echo yes || echo no)
check_equals "shop delete returns success" "yes" "$DELETE_OK"

OUTBOX_PURGED=$(docker compose exec -T shop-db psql -U cascade -d shop -Atqc "SELECT COUNT(*) FROM outbox WHERE payload->>'order_id' = '${ORDER_ID}' AND status = 'purged';")
check_equals "purged outbox rows after delete" "2" "$OUTBOX_PURGED"

# After restarting downstream services, no copies should appear.
docker compose start delivery marketing >/dev/null 2>&1 || true
wait_for_health 8001 "delivery"
wait_for_health 8003 "marketing"

for i in $(seq 1 60); do
  DELIVERY_COUNT=$(docker compose exec -T delivery-db psql -U cascade -d delivery -Atqc "SELECT COUNT(*) FROM shipments WHERE shipment_id = ${ORDER_ID};")
  PURCHASE_COUNT=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM purchases WHERE purchase_id = ${ORDER_ID};")
  EVENT_COUNT=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM delivery_events WHERE event_id = ${ORDER_ID};")

  if [ "$DELIVERY_COUNT" = "0" ] && [ "$PURCHASE_COUNT" = "0" ] && [ "$EVENT_COUNT" = "0" ]; then
    break
  fi

  sleep 1
  if [ "$i" -eq 60 ]; then
    fail "purged data reappeared after restart"
  fi
done

DELIVERY_AFTER_PURGE=$(docker compose exec -T delivery-db psql -U cascade -d delivery -Atqc "SELECT COUNT(*) FROM shipments WHERE shipment_id = ${ORDER_ID};")
MARKETING_PURCHASE_AFTER_PURGE=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM purchases WHERE purchase_id = ${ORDER_ID};")
MARKETING_EVENT_AFTER_PURGE=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM delivery_events WHERE event_id = ${ORDER_ID};")

check_equals "delivery row after purge" "0" "$DELIVERY_AFTER_PURGE"
check_equals "marketing purchase after purge" "0" "$MARKETING_PURCHASE_AFTER_PURGE"
check_equals "marketing event after purge" "0" "$MARKETING_EVENT_AFTER_PURGE"

echo "PASS: purge test completed"
