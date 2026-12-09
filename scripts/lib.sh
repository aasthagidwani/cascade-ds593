# Shared helpers for the shell regression tests. Sourced by each test; not run on its own.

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
