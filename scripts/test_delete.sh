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

# Create a shared order and a second order owned only by user 30, then delete user 30 through the coordinator.
USER_ID=30
COOWNER_ID=31
SHARED_ORDER_ID=3000
SECOND_ORDER_ID=3001

curl -sS -X POST http://127.0.0.1:8000/users -H 'Content-Type: application/json' -d "{\"user_id\":${USER_ID},\"name\":\"Ana\"}" >/dev/null
curl -sS -X POST http://127.0.0.1:8000/users -H 'Content-Type: application/json' -d "{\"user_id\":${COOWNER_ID},\"name\":\"Ben\"}" >/dev/null
curl -sS -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' -d "{\"order_id\":${SHARED_ORDER_ID},\"user_id\":${USER_ID},\"product\":\"lamp\",\"address\":\"30 Main St\",\"co_owner_ids\":[${COOWNER_ID}]}" >/dev/null
curl -sS -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' -d "{\"order_id\":${SECOND_ORDER_ID},\"user_id\":${USER_ID},\"product\":\"book\",\"address\":\"30 Main St\"}" >/dev/null

if ! poll_contains "http://127.0.0.1:8003/purchases" '"purchase_id":3000' || ! poll_contains "http://127.0.0.1:8003/purchases" '"purchase_id":3001'; then
  fail "marketing did not receive orders 3000 and 3001"
fi

DELETE_RESPONSE=$(curl -sS -X DELETE http://127.0.0.1:8002/users/${USER_ID})
OP_ID=$(printf '%s' "$DELETE_RESPONSE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["operation_id"])')

for i in $(seq 1 60); do
  STATUS_RESPONSE=$(curl -sS "http://127.0.0.1:8002/deletions/${OP_ID}")
  STATUS=$(printf '%s' "$STATUS_RESPONSE" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status","pending"))' 2>/dev/null || echo pending)
  if [ "$STATUS" = "completed" ]; then
    break
  fi
  sleep 1
  if [ "$i" -eq 60 ]; then
    fail "coordinator delete did not reach completed within 60 seconds"
  fi
done

check_equals "coordinator status" "completed" "$(printf '%s' "$(curl -sS "http://127.0.0.1:8002/deletions/${OP_ID}")" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status","pending"))')"

SHOP_LIVE_COUNT=$(docker compose exec -T shop-db psql -U cascade -d shop -Atqc "SELECT COUNT(*) FROM orders WHERE order_id IN (${SHARED_ORDER_ID}, ${SECOND_ORDER_ID}) AND user_id = ${COOWNER_ID};")
check_equals "shop kept order count" "5" "$SHOP_LIVE_COUNT"

SHOP_DELETED_COUNT=$(docker compose exec -T shop-db psql -U cascade -d shop -Atqc "SELECT COUNT(*) FROM orders WHERE order_id = ${SECOND_ORDER_ID};")
check_equals "shop deleted second order count" "0" "$SHOP_DELETED_COUNT"

SHOP_OWNER_COUNT=$(docker compose exec -T shop-db psql -U cascade -d shop -Atqc "SELECT COUNT(*) FROM order_owners WHERE order_id = ${SHARED_ORDER_ID} AND user_id = ${COOWNER_ID};")
check_equals "shop remaining owner row" "1" "$SHOP_OWNER_COUNT"

USER_STATE_30_SHOP=$(docker compose exec -T shop-db psql -U cascade -d shop -Atqc "SELECT COUNT(*) FROM user_state WHERE user_id = ${USER_ID} AND status = 'deleted';")
check_equals "shop tombstone for user 30" "1" "$USER_STATE_30_SHOP"

DELIVERY_KEPT=$(docker compose exec -T delivery-db psql -U cascade -d delivery -Atqc "SELECT COUNT(*) FROM shipments WHERE shipment_id = ${SHARED_ORDER_ID};")
check_equals "delivery kept shipment count" "1" "$DELIVERY_KEPT"

DELIVERY_DELETED=$(docker compose exec -T delivery-db psql -U cascade -d delivery -Atqc "SELECT COUNT(*) FROM shipments WHERE shipment_id = ${SECOND_ORDER_ID};")
check_equals "delivery deleted shipment count" "0" "$DELIVERY_DELETED"

DELIVERY_LINEAGE_DELETED=$(docker compose exec -T delivery-db psql -U cascade -d delivery -Atqc "SELECT COUNT(*) FROM lineage WHERE local_table = 'shipments' AND local_id = ${SECOND_ORDER_ID};")
check_equals "delivery lineage for deleted shipment" "0" "$DELIVERY_LINEAGE_DELETED"

DELIVERY_LINEAGE_KEPT=$(docker compose exec -T delivery-db psql -U cascade -d delivery -Atqc "SELECT COUNT(*) FROM lineage WHERE local_table = 'shipments' AND local_id = ${SHARED_ORDER_ID};")
check_equals "delivery lineage for kept shipment" "1" "$DELIVERY_LINEAGE_KEPT"

USER_STATE_30_DELIVERY=$(docker compose exec -T delivery-db psql -U cascade -d delivery -Atqc "SELECT COUNT(*) FROM user_state WHERE user_id = ${USER_ID} AND status = 'deleted';")
check_equals "delivery tombstone for user 30" "1" "$USER_STATE_30_DELIVERY"

MARKETING_KEPT=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM purchases WHERE purchase_id = ${SHARED_ORDER_ID};")
check_equals "marketing kept purchase count" "1" "$MARKETING_KEPT"

MARKETING_DELETED=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM purchases WHERE purchase_id = ${SECOND_ORDER_ID};")
check_equals "marketing deleted purchase count" "0" "$MARKETING_DELETED"

MARKETING_LINEAGE_DELETED=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM lineage WHERE local_table = 'purchases' AND local_id = ${SECOND_ORDER_ID};")
check_equals "marketing lineage for deleted purchase" "0" "$MARKETING_LINEAGE_DELETED"

MARKETING_LINEAGE_KEPT=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM lineage WHERE local_table = 'purchases' AND local_id = ${SHARED_ORDER_ID};")
check_equals "marketing lineage for kept purchase" "1" "$MARKETING_LINEAGE_KEPT"

MARKETING_EVENTS_FOR_30=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM delivery_events WHERE user_id = ${USER_ID};")
check_equals "marketing event rows for deleted user 30" "0" "$MARKETING_EVENTS_FOR_30"

MARKETING_EVENT_OWNERS_FOR_30=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM delivery_event_owners WHERE user_id = ${USER_ID};")
check_equals "marketing delivery event owners for deleted user 30" "0" "$MARKETING_EVENT_OWNERS_FOR_30"

USER_STATE_30_MARKETING=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM user_state WHERE user_id = ${USER_ID} AND status = 'deleted';")
check_equals "marketing tombstone for user 30" "1" "$USER_STATE_30_MARKETING"

PROFILE_COUNT=$(docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "SELECT COUNT(*) FROM profiles WHERE user_id = ${COOWNER_ID};")
check_equals "marketing profile for remaining user" "1" "$PROFILE_COUNT"

echo "PASS: delete and lineage test completed"
