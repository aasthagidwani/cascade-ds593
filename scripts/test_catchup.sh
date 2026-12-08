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

health_code() {
  curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$1/health" || true
}

delivery_sql() {
  docker compose exec -T delivery-db psql -U cascade -d delivery -Atqc "$1"
}

marketing_sql() {
  docker compose exec -T marketing-db psql -U cascade -d marketing -Atqc "$1"
}

utc_now() {
  date -u +%Y-%m-%dT%H:%M:%SZ
}

wait_for_shipment() {
  local shipment_id="$1"

  for i in $(seq 1 60); do
    if [ "$(delivery_sql "SELECT COUNT(*) FROM shipments WHERE shipment_id = ${shipment_id};")" = "1" ]; then
      return 0
    fi
    sleep 1
  done

  fail "shipment ${shipment_id} did not reach delivery within 60 seconds"
}

# Brings everything back up if a check fails part-way, so later scripts are not left
# with stopped containers.
restore_stack() {
  docker compose start coordinator coordinator-worker delivery marketing >/dev/null 2>&1 || true
}
trap restore_stack EXIT

RUN_TEST1=1
RUN_TEST2=1
case "${1:-}" in
  --test1) RUN_TEST2=0 ;;
  --test2) RUN_TEST1=0 ;;
esac

wait_for_health 8000 "shop"
wait_for_health 8001 "delivery"
wait_for_health 8002 "coordinator"
wait_for_health 8003 "marketing"

# ---------------------------------------------------------------------------
# Test 1: a deletion issued while delivery is down is applied by its startup catch-up.
# ---------------------------------------------------------------------------
if [ "$RUN_TEST1" = "1" ]; then
  echo "--- test 1: catch-up applies missed deletions ---"
  USER_ID=40
  ORDER_ID=4000

  curl -sS -X POST http://127.0.0.1:8000/users -H 'Content-Type: application/json' -d "{\"user_id\":${USER_ID},\"name\":\"Catchup Forty\"}" >/dev/null
  curl -sS -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' -d "{\"order_id\":${ORDER_ID},\"user_id\":${USER_ID},\"product\":\"catch-up lamp\",\"address\":\"4000 Catchup St\"}" >/dev/null
  wait_for_shipment "$ORDER_ID"
  pass "shipment ${ORDER_ID} reached delivery"

  docker compose stop delivery >/dev/null 2>&1

  DELETE_RESPONSE=$(curl -sS -X DELETE "http://127.0.0.1:8002/users/${USER_ID}")
  OPERATION_ID=$(echo "$DELETE_RESPONSE" | python3 -c 'import json, sys; print(json.load(sys.stdin)["operation_id"])')
  [ -n "$OPERATION_ID" ] || fail "coordinator did not return an operation_id: ${DELETE_RESPONSE}"

  RESTART_AT=$(utc_now)
  docker compose start delivery >/dev/null 2>&1
  wait_for_health 8001 "delivery"

  check_equals "delivery shipment ${ORDER_ID} removed by catch-up" "0" \
    "$(delivery_sql "SELECT COUNT(*) FROM shipments WHERE shipment_id = ${ORDER_ID};")"
  check_equals "delivery tombstone for user ${USER_ID}" "deleted" \
    "$(delivery_sql "SELECT status FROM user_state WHERE user_id = ${USER_ID};")"

  CATCHUP_LINE=$(docker compose logs --no-log-prefix --since "$RESTART_AT" delivery 2>/dev/null | grep -o 'catch-up complete: [0-9]* users' | tail -1 || true)
  CATCHUP_USERS=$(echo "$CATCHUP_LINE" | grep -o '[0-9][0-9]*' || true)
  if [ -n "$CATCHUP_USERS" ] && [ "$CATCHUP_USERS" -ge 1 ]; then
    pass "delivery log has '${CATCHUP_LINE}'"
  else
    fail "delivery log has no 'catch-up complete: N users' with N >= 1 (got '${CATCHUP_LINE}')"
  fi

  OPERATION_STATUS=""
  for i in $(seq 1 90); do
    OPERATION_STATUS=$(curl -s "http://127.0.0.1:8002/deletions/${OPERATION_ID}" | python3 -c 'import json, sys; print(json.load(sys.stdin)["status"])' 2>/dev/null || true)
    [ "$OPERATION_STATUS" = "completed" ] && break
    sleep 1
  done
  check_equals "coordinator operation ${OPERATION_ID} status" "completed" "$OPERATION_STATUS"

  echo "PASS: catch-up deletion test completed"
fi

# ---------------------------------------------------------------------------
# Test 2: delivery-relay holds outbox messages while delivery is not ready.
# The user stays active, so write guards cannot be what holds the message back.
# Marketing is brought up (and finishes its own catch-up) before the coordinator is
# stopped, so marketing can accept the event; only the relay's health gate can hold it.
# ---------------------------------------------------------------------------
if [ "$RUN_TEST2" = "1" ]; then
  echo "--- test 2: relay holds messages while its service is catching up ---"
  USER_ID=41
  ORDER_ID=4100
  SHIPMENT_QUERY="SELECT COUNT(*) FROM delivery_events WHERE shipment_id = ${ORDER_ID};"
  OUTBOX_PENDING_QUERY="SELECT COUNT(*) FROM outbox WHERE dest_service = 'marketing' AND payload->>'shipment_id' = '${ORDER_ID}' AND status = 'pending';"

  curl -sS -X POST http://127.0.0.1:8000/users -H 'Content-Type: application/json' -d "{\"user_id\":${USER_ID},\"name\":\"Catchup FortyOne\"}" >/dev/null
  docker compose stop marketing >/dev/null 2>&1
  curl -sS -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' -d "{\"order_id\":${ORDER_ID},\"user_id\":${USER_ID},\"product\":\"catch-up desk\",\"address\":\"4100 Catchup St\"}" >/dev/null
  wait_for_shipment "$ORDER_ID"

  for i in $(seq 1 60); do
    [ "$(delivery_sql "$OUTBOX_PENDING_QUERY")" = "1" ] && break
    sleep 1
    [ "$i" -eq 60 ] && fail "no pending delivery outbox row to marketing for shipment ${ORDER_ID}"
  done
  pass "delivery has shipment ${ORDER_ID} and a pending outbox row to marketing"

  # While delivery is down its relay cannot reach /health and must not send.
  docker compose stop delivery >/dev/null 2>&1
  docker compose start marketing >/dev/null 2>&1
  wait_for_health 8003 "marketing"

  docker compose stop coordinator coordinator-worker >/dev/null 2>&1
  docker compose start delivery >/dev/null 2>&1

  DELIVERY_HEALTH=""
  for i in $(seq 1 60); do
    DELIVERY_HEALTH=$(curl -s -w ' %{http_code}' http://127.0.0.1:8001/health || true)
    case "$DELIVERY_HEALTH" in *" 000") ;; *) break ;; esac
    sleep 1
  done
  check_equals "delivery /health while coordinator is down" '{"status":"catching_up"} 503' "$DELIVERY_HEALTH"

  WINDOW_START=$(utc_now)
  sleep 20

  check_equals "marketing /health during window" "200" "$(health_code 8003)"
  check_equals "delivery /health still catching up after window" "503" "$(health_code 8001)"
  check_equals "marketing has no delivery_event for shipment ${ORDER_ID} during window" "0" "$(marketing_sql "$SHIPMENT_QUERY")"
  check_equals "delivery outbox row for shipment ${ORDER_ID} still pending" "1" "$(delivery_sql "$OUTBOX_PENDING_QUERY")"

  NOT_READY_LINES=$(docker compose logs --no-log-prefix --since "$WINDOW_START" delivery-relay 2>/dev/null | grep -c 'service not ready, waiting' || true)
  if [ "$NOT_READY_LINES" -ge 1 ]; then
    pass "delivery-relay logged 'service not ready, waiting' during window (${NOT_READY_LINES} lines)"
  else
    fail "delivery-relay did not log 'service not ready, waiting' during window"
  fi

  docker compose start coordinator coordinator-worker >/dev/null 2>&1

  DELIVERY_CODE=""
  for i in $(seq 1 60); do
    DELIVERY_CODE=$(health_code 8001)
    [ "$DELIVERY_CODE" = "200" ] && break
    sleep 1
  done
  check_equals "delivery /health after coordinator returns" "200" "$DELIVERY_CODE"

  EVENT_COUNT=""
  for i in $(seq 1 60); do
    EVENT_COUNT=$(marketing_sql "$SHIPMENT_QUERY")
    [ "$EVENT_COUNT" = "1" ] && break
    sleep 1
  done
  check_equals "marketing delivery_event for shipment ${ORDER_ID} arrives" "1" "$EVENT_COUNT"

  echo "PASS: relay readiness gate test completed"
fi
