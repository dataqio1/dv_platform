#!/usr/bin/env bash
# Functional test: upload a YAML-defined ETL tool (CDC Type-2 convention) — real, no mocks.
#
# Boots a real dvp server and makes REAL HTTP calls through the full stack
# (API → MetadataConventionService → store). No external services needed, so it runs anywhere.
#
# Proves: the shipped template downloads; a filled YAML uploads and becomes a GROUP-SCOPED tool
# (tenant data, not a sys: preset); it lists; it round-trips back to YAML; and a bad upload is
# rejected with a helpful message.
#
#   tests/scripts/test_etl_tool_upload.sh
#   BASE_URL=http://app.example.com tests/scripts/test_etl_tool_upload.sh   # against a remote server
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"
PY="$REPO_ROOT/.venv/bin/python"
PORT="${PORT:-8081}"
BASE_URL="${BASE_URL:-http://127.0.0.1:$PORT}"
API="$BASE_URL/api/v1"
CONV="$API/metadata-conventions"
SERVER_PID=""
PASS=0; FAIL=0

cleanup() { [[ -n "$SERVER_PID" ]] && kill "$SERVER_PID" 2>/dev/null; }
trap cleanup EXIT
jget() { "$PY" -c "import sys,json; d=json.load(sys.stdin); print($2)" <<<"$1"; }
check()   { if [[ "$2" == "$3" ]]; then echo "  ✅ $1"; PASS=$((PASS+1)); else echo "  ❌ $1 — expected [$3] got [$2]"; FAIL=$((FAIL+1)); fi; }
checkne() { if [[ "$2" != "$3" ]]; then echo "  ✅ $1 ($2)"; PASS=$((PASS+1)); else echo "  ❌ $1 — unexpected [$2]"; FAIL=$((FAIL+1)); fi; }

# ----------------------------- boot server (if local) -----------------------------
if [[ "$BASE_URL" == "http://127.0.0.1:$PORT" ]]; then
  echo "▶ starting server on :$PORT"
  PYTHONPATH="$REPO_ROOT/src" DVP_API_PORT="$PORT" "$REPO_ROOT/.venv/bin/dvp" run >/tmp/dvp_etltest.log 2>&1 &
  SERVER_PID=$!
  for _ in $(seq 1 30); do curl -sf "$API/health" >/dev/null 2>&1 && break; sleep 0.3; done
fi
curl -sf "$API/health" >/dev/null || { echo "server not reachable at $BASE_URL"; cat /tmp/dvp_etltest.log 2>/dev/null; exit 1; }
echo "▶ server healthy at $BASE_URL"

# ----------------------------- 1. download the shipped template -----------------------------
TMPL=$(curl -s "$CONV/template")
check "template contains roles block" "$(grep -c 'roles:' <<<"$TMPL")" "1"
check "template mentions surrogate_key" "$(grep -c 'surrogate_key' <<<"$TMPL")" "1"

# ----------------------------- 2. upload a filled YAML (all 7 CDC Type-2 roles) -----------------------------
read -r -d '' FILLED <<'YAML'
name: Acme CDC
roles:
  surrogate_key: SK_ID
  business_key: CUSTOMER_ID
  effective_from: EFF_FROM
  effective_to: EFF_TO
  current_flag: IS_CURRENT
  version: VER
  record_hash: ROW_HASH
scd2:
  active_mode: end_date
  high_date_value: "9999-12-31"
  open_end_is_null: true
YAML

UP=$(curl -s -X POST "$CONV/upload" -H 'content-type: application/x-yaml' --data-binary "$FILLED")
CONV_ID=$(jget "$UP" "d.get('data',{}).get('id','')")
check "upload returned an id"            "$(jget "$UP" "'id' in d.get('data',{})")" "True"
check "name persisted"                   "$(jget "$UP" "d['data']['name']")" "Acme CDC"
check "business_key mapped"              "$(jget "$UP" "d['data']['roles']['business_key']")" "CUSTOMER_ID"
checkne "is tenant data, not sys: preset" "$(jget "$UP" "d['data']['id'].startswith('sys:')")" "True"

# ----------------------------- 3. appears in the library -----------------------------
LIST=$(curl -s "$CONV")
check "new tool listed" "$(jget "$LIST" "any(c['id']=='$CONV_ID' for c in d['data'])")" "True"

# ----------------------------- 4. round-trips back to YAML -----------------------------
YAML_OUT=$(curl -s "$CONV/$CONV_ID/yaml")
check "yaml export has the tool name" "$(grep -c 'Acme CDC' <<<"$YAML_OUT")" "1"
check "yaml export has record_hash"   "$(grep -c 'record_hash' <<<"$YAML_OUT")" "1"

# ----------------------------- 5. bad upload rejected with a helpful message -----------------------------
BAD=$(curl -s -o /tmp/dvp_bad.json -w '%{http_code}' -X POST "$CONV/upload" \
  -H 'content-type: application/x-yaml' --data-binary $'name: X\nroles:\n  not_a_role: C\n')
check "bad role → 422"            "$BAD" "422"
check "error names the bad role"  "$(grep -c 'unknown role' /tmp/dvp_bad.json)" "1"

echo
echo "────────────────────────────"
echo "PASS=$PASS FAIL=$FAIL"
[[ "$FAIL" -eq 0 ]] || exit 1
