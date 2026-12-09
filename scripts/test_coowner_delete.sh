#!/usr/bin/env bash
# Regression test: shop orders and deletions with co-owners that do not exist in shop.
# Run from a clean stack (ids 7201-7502 are used once).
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

shop_sql() {
  docker compose exec -T shop-db psql -U cascade -d shop -v ON_ERROR_STOP=1 -Atqc "$1"
}

create_user() {
  curl -sS -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:8000/users \
    -H 'Content-Type: application/json' -d "{\"user_id\":$1,\"name\":\"$2\"}"
}

create_order() {
  # order_id user_id co_owner_ids(json list)
  curl -sS -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:8000/orders \
    -H 'Content-Type: application/json' \
    -d "{\"order_id\":$1,\"user_id\":$2,\"product\":\"co-owner test\",\"address\":\"$1 Owner St\",\"co_owner_ids\":$3}"
}

# Inserts an order the way shop stored it before unknown co-owners were rejected:
# the order, an owner row per owner and an active user_state row per owner.
insert_legacy_order() {
  local order_id="$1"
  local primary="$2"
  shift 2
  local owners="$primary $*"
  local sql="INSERT INTO orders (order_id, user_id, product, address) VALUES (${order_id}, ${primary}, 'legacy', 'legacy');"
  for owner in $owners; do
    sql="${sql} INSERT INTO order_owners (order_id, user_id) VALUES (${order_id}, ${owner});"
    sql="${sql} INSERT INTO user_state (user_id, status) VALUES (${owner}, 'active') ON CONFLICT (user_id) DO NOTHING;"
  done
  shop_sql "BEGIN; ${sql} COMMIT;" >/dev/null
}

RUN_A=1; RUN_B=1; RUN_C=1; RUN_D=1
case "${1:-}" in
  --a) RUN_B=0; RUN_C=0; RUN_D=0 ;;
  --b) RUN_A=0; RUN_C=0; RUN_D=0 ;;
  --c) RUN_A=0; RUN_B=0; RUN_D=0 ;;
  --d) RUN_A=0; RUN_B=0; RUN_C=0 ;;
esac

wait_for_health 8000 "shop"
wait_for_health 8001 "delivery"
wait_for_health 8002 "coordinator"
wait_for_health 8003 "marketing"

# A: an order naming a co-owner who has no shop user is rejected and leaves nothing behind.
if [ "$RUN_A" = "1" ]; then
  echo "--- a: unknown co-owner rejected at order creation ---"
  check_equals "create user 7201" "201" "$(create_user 7201 Owner)"
  check_equals "order with unknown co-owner 7202 rejected" "404" "$(create_order 7201 7201 '[7202]')"
  check_equals "no order row for rejected order" "0" "$(shop_sql "SELECT COUNT(*) FROM orders WHERE order_id = 7201;")"
  check_equals "no owner rows for rejected order" "0" "$(shop_sql "SELECT COUNT(*) FROM order_owners WHERE order_id = 7201;")"
  check_equals "no outbox rows for rejected order" "0" "$(shop_sql "SELECT COUNT(*) FROM outbox WHERE payload->>'order_id' = '7201';")"
  check_equals "no user_state row created for unknown co-owner" "0" "$(shop_sql "SELECT COUNT(*) FROM user_state WHERE user_id = 7202;")"
fi

# B: an existing order whose only other owner has no shop user (stored before the fix)
# no longer blocks deleting its primary owner through the coordinator.
if [ "$RUN_B" = "1" ]; then
  echo "--- b: legacy order with only a nonexistent co-owner can be deleted ---"
  check_equals "create user 7301" "201" "$(create_user 7301 Owner)"
  insert_legacy_order 7301 7301 7302
  check_equals "legacy order 7301 owners" "7301,7302" \
    "$(shop_sql "SELECT string_agg(user_id::text, ',' ORDER BY user_id) FROM order_owners WHERE order_id = 7301;")"

  OPERATION_ID=$(curl -sS -X DELETE http://127.0.0.1:8002/users/7301 | python3 -c 'import json, sys; print(json.load(sys.stdin)["operation_id"])')
  SHOP_TARGET=""
  for i in $(seq 1 60); do
    SHOP_TARGET=$(curl -s "http://127.0.0.1:8002/deletions/${OPERATION_ID}" | python3 -c '
import json, sys
target = next(t for t in json.load(sys.stdin)["services"] if t["service_name"] == "shop")
print(target["status"], "attempts=%s" % target["attempts"], "last_error=%s" % (target["last_error"] or "").splitlines()[0:1])' || true)
    case "$SHOP_TARGET" in completed*) break ;; esac
    sleep 1
  done
  check_equals "coordinator shop target for user 7301" "completed" "${SHOP_TARGET%% *}"
  check_equals "legacy order 7301 deleted" "0" "$(shop_sql "SELECT COUNT(*) FROM orders WHERE order_id = 7301;")"
  check_equals "legacy order 7301 owner rows deleted" "0" "$(shop_sql "SELECT COUNT(*) FROM order_owners WHERE order_id = 7301;")"
  check_equals "user 7301 row deleted" "0" "$(shop_sql "SELECT COUNT(*) FROM users WHERE user_id = 7301;")"
  check_equals "user 7301 tombstone" "deleted" "$(shop_sql "SELECT status FROM user_state WHERE user_id = 7301;")"
fi

# C: when a real co-owner remains, the order passes to the lowest-id co-owner that has a
# shop user, skipping a nonexistent co-owner with a lower id.
if [ "$RUN_C" = "1" ]; then
  echo "--- c: order passes to the real co-owner, not the nonexistent one ---"
  check_equals "create user 7401" "201" "$(create_user 7401 Owner)"
  check_equals "create user 7403" "201" "$(create_user 7403 CoOwner)"
  insert_legacy_order 7401 7401 7402 7403
  check_equals "delete user 7401 in shop" "200" \
    "$(curl -sS -o /dev/null -w '%{http_code}' -X DELETE http://127.0.0.1:8000/users/7401)"
  check_equals "order 7401 kept" "1" "$(shop_sql "SELECT COUNT(*) FROM orders WHERE order_id = 7401;")"
  check_equals "order 7401 primary owner is real co-owner 7403" "7403" "$(shop_sql "SELECT user_id FROM orders WHERE order_id = 7401;")"
  check_equals "order 7401 owners after delete" "7402,7403" \
    "$(shop_sql "SELECT string_agg(user_id::text, ',' ORDER BY user_id) FROM order_owners WHERE order_id = 7401;")"
  check_equals "user 7401 tombstone" "deleted" "$(shop_sql "SELECT status FROM user_state WHERE user_id = 7401;")"
fi

# D: write guards are unchanged: a deleted co-owner is still rejected with 410, and a real
# co-owner is still accepted.
if [ "$RUN_D" = "1" ]; then
  echo "--- d: deleted co-owner still 410, real co-owner still accepted ---"
  check_equals "create user 7501" "201" "$(create_user 7501 Owner)"
  check_equals "create user 7502" "201" "$(create_user 7502 CoOwner)"
  check_equals "create user 7503" "201" "$(create_user 7503 CoOwner)"
  check_equals "delete user 7502 in shop" "200" \
    "$(curl -sS -o /dev/null -w '%{http_code}' -X DELETE http://127.0.0.1:8000/users/7502)"
  check_equals "order with deleted co-owner 7502 rejected" "410" "$(create_order 7501 7501 '[7502]')"
  check_equals "order with real co-owner 7503 accepted" "201" "$(create_order 7502 7501 '[7503]')"
fi

echo "PASS: co-owner deletion test completed"
