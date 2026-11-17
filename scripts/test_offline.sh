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

# Stop delivery while the shop creates a new order. The message must remain queued and retry.
USER_ID=3002
ORDER_ID=3002

docker compose stop delivery >/dev/null 2>&1 || true

curl -sS -X POST http://127.0.0.1:8000/users -H 'Content-Type: application/json' -d "{\"user_id\":${USER_ID},\"name\":\"Mia\"}" >/dev/null
curl -sS -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' -d "{\"order_id\":${ORDER_ID},\"user_id\":${USER_ID},\"product\":\"offline chair\",\"address\":\"3002 Offline St\"}" >/dev/null

for i in $(seq 1 60); do
  OUTBOX_PENDING=$(docker compose exec -T shop-db psql -U cascade -d shop -Atqc "SELECT COUNT(*) FROM outbox WHERE payload->>'order_id' = '${ORDER_ID}' AND dest_service = 'delivery' AND status = 'pending';")
  ATTEMPTS=$(docker compose exec -T shop-db psql -U cascade -d shop -Atqc "SELECT COUNT(*) FROM outbox WHERE payload->>'order_id' = '${ORDER_ID}' AND dest_service = 'delivery' AND attempts > 0;")

  if [ "$OUTBOX_PENDING" = "1" ] && [ "$ATTEMPTS" = "1" ]; then
    break
  fi

  sleep 1
  if [ "$i" -eq 60 ]; then
    fail "delivery outbox never reached pending + retry state while offline"
  fi
done

PENDING_OUTBOX_QUERY="SELECT COUNT(*) FROM outbox WHERE payload->>'order_id' = '${ORDER_ID}' AND dest_service = 'delivery' AND status = 'pending';"
RETRY_OUTBOX_QUERY="SELECT COUNT(*) FROM outbox WHERE payload->>'order_id' = '${ORDER_ID}' AND dest_service = 'delivery' AND attempts > 0;"

PENDING_OUTBOX_COUNT=$(docker compose exec -T shop-db psql -U cascade -d shop -Atqc "$PENDING_OUTBOX_QUERY")
RETRY_OUTBOX_COUNT=$(docker compose exec -T shop-db psql -U cascade -d shop -Atqc "$RETRY_OUTBOX_QUERY")

check_equals "delivery outbox stays pending while offline" "1" "$PENDING_OUTBOX_COUNT"
check_equals "delivery outbox has retry attempts" "1" "$RETRY_OUTBOX_COUNT"

# Bring delivery back and wait for the shared data to flow through the whole path.
docker compose start delivery >/dev/null 2>&1 || true
wait_for_health 8001 "delivery"

for i in $(seq 1 60); do
  DELIVERY_COUNT=$(docker compose exec -T delivery-db psql -U cascade -d delivery -Atqc "SELECT COUNT(*) FROM shipments WHERE shipment_id = ${ORDER_ID};")
  OUTBOX_SENT=$(docker compose exec -T shop-db psql -U cascade -d shop -Atqc "SELECT COUNT(*) FROM outbox WHERE payload->>'order_id' = '${ORDER_ID}' AND dest_service = 'delivery' AND status = 'sent';")
  MARKETING_EVENT_COUNT=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM delivery_events WHERE event_id = ${ORDER_ID};")

  if [ "$DELIVERY_COUNT" = "1" ] && [ "$OUTBOX_SENT" = "1" ] && [ "$MARKETING_EVENT_COUNT" = "1" ]; then
    break
  fi

  sleep 1
  if [ "$i" -eq 60 ]; then
    fail "offline delivery recovery did not complete within 60 seconds"
  fi
done

DELIVERY_AFTER_RECOVERY=$(docker compose exec -T delivery-db psql -U cascade -d delivery -Atqc "SELECT COUNT(*) FROM shipments WHERE shipment_id = ${ORDER_ID};")
OUTBOX_AFTER_RECOVERY=$(docker compose exec -T shop-db psql -U cascade -d shop -Atqc "SELECT COUNT(*) FROM outbox WHERE payload->>'order_id' = '${ORDER_ID}' AND dest_service = 'delivery' AND status = 'sent';")
MARKETING_EVENT_AFTER_RECOVERY=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM delivery_events WHERE event_id = ${ORDER_ID};")

check_equals "shipment arrives after delivery recovers" "1" "$DELIVERY_AFTER_RECOVERY"
check_equals "delivery outbox row is sent" "1" "$OUTBOX_AFTER_RECOVERY"
check_equals "marketing delivery event arrives" "1" "$MARKETING_EVENT_AFTER_RECOVERY"

echo "PASS: offline recovery test completed"
