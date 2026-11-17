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

poll_contains() {
  local url="$1"
  local needle="$2"

  for i in $(seq 1 60); do
    body=$(curl -fsS "$url" 2>/dev/null || true)
    if printf '%s' "$body" | grep -q "$needle"; then
      return 0
    fi
    sleep 1
  done

  return 1
}

wait_for_health 8000 "shop"
wait_for_health 8001 "delivery"
wait_for_health 8002 "coordinator"
wait_for_health 8003 "marketing"

USER_ID=2001
COOWNER_ID=2002
ORDER_ID=2000

curl -sS -X POST http://127.0.0.1:8000/users -H 'Content-Type: application/json' -d "{\"user_id\":${USER_ID},\"name\":\"Alice\"}" >/dev/null
curl -sS -X POST http://127.0.0.1:8000/users -H 'Content-Type: application/json' -d "{\"user_id\":${COOWNER_ID},\"name\":\"Bob\"}" >/dev/null

curl -sS -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' -d "{\"order_id\":${ORDER_ID},\"user_id\":${USER_ID},\"product\":\"shared box\",\"address\":\"200 Shared St\",\"co_owner_ids\":[${COOWNER_ID}]}" >/dev/null

if ! poll_contains "http://127.0.0.1:8003/purchases" '"purchase_id":2000'; then
  fail "marketing did not receive the shared purchase"
fi

DELIVERY_COUNT=$(docker compose exec -T delivery-db psql -U cascade -d delivery -Atqc "SELECT COUNT(*) FROM shipments WHERE shipment_id = ${ORDER_ID};")
check_equals "delivery shipment count for shared order" "1" "$DELIVERY_COUNT"

DELIVERY_OWNER_COUNT=$(docker compose exec -T delivery-db psql -U cascade -d delivery -Atqc "SELECT COUNT(*) FROM shipment_owners WHERE shipment_id = ${ORDER_ID};")
check_equals "delivery owner count for shared order" "2" "$DELIVERY_OWNER_COUNT"

MARKETING_COUNT=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM purchases WHERE purchase_id = ${ORDER_ID};")
check_equals "marketing purchase count for shared order" "1" "$MARKETING_COUNT"

MARKETING_OWNER_COUNT=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM purchase_owners WHERE purchase_id = ${ORDER_ID};")
check_equals "marketing owner count for shared order" "2" "$MARKETING_OWNER_COUNT"

DIGEST=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT STRING_AGG(user_id::text, ',' ORDER BY user_id) FROM purchase_owners WHERE purchase_id = ${ORDER_ID};")
check_equals "shared owners in marketing" "2001,2002" "$DIGEST"

LINEAGE_DELIVERY=$(docker compose exec -T delivery-db psql -U cascade -d delivery -Atqc "SELECT COUNT(*) FROM lineage WHERE local_table = 'shipments' AND local_id = ${ORDER_ID} AND source_service = 'shop' AND source_table = 'orders' AND source_id = ${ORDER_ID};")
check_equals "delivery lineage for shared shipment" "1" "$LINEAGE_DELIVERY"

LINEAGE_PURCHASE=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM lineage WHERE local_table = 'purchases' AND local_id = ${ORDER_ID} AND source_service = 'shop' AND source_table = 'orders' AND source_id = ${ORDER_ID};")
check_equals "marketing purchase lineage" "1" "$LINEAGE_PURCHASE"

LINEAGE_EVENT=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM lineage WHERE local_table = 'delivery_events' AND local_id = ${ORDER_ID} AND source_service = 'delivery' AND source_table = 'shipments' AND source_id = ${ORDER_ID};")
check_equals "marketing delivery event lineage" "1" "$LINEAGE_EVENT"

MARKETING_EVENT_COUNT=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM delivery_events WHERE event_id = ${ORDER_ID};")
check_equals "marketing delivery event arrives" "1" "$MARKETING_EVENT_COUNT"

DUPLICATE_MSG_ID=$(python3 -c 'import uuid; print(uuid.uuid4())')
DUPLICATE_PAYLOAD="{\"msg_type\":\"shipment_created\",\"payload\":{\"shipment_id\":${ORDER_ID},\"user_id\":${USER_ID},\"order_id\":${ORDER_ID},\"address\":\"200 Shared St\",\"co_owner_ids\":[${COOWNER_ID}]}}"
FIRST_DUPLICATE_RESPONSE=$(curl -sS -X POST http://127.0.0.1:8001/ingest -H 'Content-Type: application/json' -H "X-Msg-Id: ${DUPLICATE_MSG_ID}" -d "$DUPLICATE_PAYLOAD")
FIRST_DUPLICATE_STATUS=$(printf '%s' "$FIRST_DUPLICATE_RESPONSE" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status","missing"))')
check_equals "first duplicate ingest status" "accepted" "$FIRST_DUPLICATE_STATUS"

SECOND_DUPLICATE_RESPONSE=$(curl -sS -X POST http://127.0.0.1:8001/ingest -H 'Content-Type: application/json' -H "X-Msg-Id: ${DUPLICATE_MSG_ID}" -d "$DUPLICATE_PAYLOAD")
SECOND_DUPLICATE_STATUS=$(printf '%s' "$SECOND_DUPLICATE_RESPONSE" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status","missing"))')
check_equals "duplicate ingest status" "duplicate" "$SECOND_DUPLICATE_STATUS"

DUPLICATE_MESSAGE_COUNT=$(docker compose exec -T delivery-db psql -U cascade -d delivery -Atqc "SELECT COUNT(*) FROM processed_messages WHERE msg_id = '${DUPLICATE_MSG_ID}';")
check_equals "processed message count stays one" "1" "$DUPLICATE_MESSAGE_COUNT"

echo "PASS: sharing test completed"
