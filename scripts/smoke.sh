#!/usr/bin/env bash
# End-to-end check: a real n8n container calls the real agent container.
set -euo pipefail
cd "$(dirname "$0")/.."
image="docker.n8n.io/n8nio/n8n:2.50.16"
run="hr-smoke-$$"
service="$(openssl rand -hex 16)" manager="$(openssl rand -hex 16)" intake="$(openssl rand -hex 16)"
work="$(mktemp -d)"

cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then docker logs --tail 40 "$run-n8n" 2>&1 || true; fi
  docker rm -f "$run-n8n" hr-agent >/dev/null 2>&1 || true
  docker volume rm "$run" >/dev/null 2>&1 || true
  docker network rm "$run" >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

cat >"$work/credentials.json" <<JSON
[
  {"id": "hr-intake", "name": "HR intake", "type": "httpHeaderAuth",
   "data": {"name": "X-HR-Key", "value": "$intake"}},
  {"id": "hr-service", "name": "HR agent service", "type": "httpHeaderAuth",
   "data": {"name": "Authorization", "value": "Bearer $service"}},
  {"id": "hr-manager", "name": "HR manager", "type": "httpHeaderAuth",
   "data": {"name": "Authorization", "value": "Bearer $manager"}}
]
JSON
cp workflows/hr-requests.json "$work/workflow.json"
chmod -R a+rX "$work"

docker build -q -t hr-automation-agent .
docker network create "$run" >/dev/null
docker volume create "$run" >/dev/null
docker run -d --name hr-agent --network "$run" \
  -e HR_SERVICE_KEY="$service" -e HR_MANAGER_KEY="$manager" hr-automation-agent >/dev/null

n8n=(-v "$run:/home/node/.n8n" -v "$work:/work:ro"
  -e "N8N_ENCRYPTION_KEY=$(openssl rand -hex 16)" -e N8N_DIAGNOSTICS_ENABLED=false)
docker run --rm "${n8n[@]}" "$image" import:credentials --input=/work/credentials.json
docker run --rm "${n8n[@]}" "$image" import:workflow --input=/work/workflow.json
docker run --rm "${n8n[@]}" "$image" publish:workflow --id=hrRequests000001
docker run -d --name "$run-n8n" --network "$run" -p 127.0.0.1:5678:5678 "${n8n[@]}" "$image" >/dev/null

send() { # path, header, body -> sets $code and $body
  code="$(curl -s -o "$work/out" -w '%{http_code}' "http://127.0.0.1:5678/webhook/$1" \
    -H "$2" -H 'Content-Type: application/json' -d "$3" || true)"
  body="$(cat "$work/out" 2>/dev/null || true)"
}
expect() { # name, code, text
  if [ "$code" != "$2" ] || [[ "$body" != *"$3"* ]]; then
    echo "FAIL $1: HTTP $code $body"; exit 1
  fi
  echo "ok   $1: HTTP $code"
}

question='{"request_id": "q1", "employee_id": "E100", "message": "How many sick days do I get?"}'
for _ in $(seq 60); do
  send hr-request "X-HR-Key: $intake" "$question"
  if [ "$code" = 200 ]; then break; fi
  sleep 1
done
year="$(($(date +%Y) + 1))"
expect "policy question" 200 "leave#sick-leave"
send hr-request "X-HR-Key: wrong" "$question"
expect "wrong key" 403 ""
send hr-request "X-HR-Key: $intake" \
  "{\"request_id\": \"q2\", \"employee_id\": \"E100\", \"message\": \"I need leave from $year-03-01 to $year-03-05\"}"
expect "leave request" 202 "pending_approval"
send hr-decision "Authorization: Bearer $manager" '{"leave_id": 1, "manager_id": "M1", "decision": "approve"}'
expect "manager approval" 200 "approved"
send hr-decision "Authorization: Bearer $manager" '{"leave_id": 1, "manager_id": "M1", "decision": "reject"}'
expect "second decision" 409 "not recorded"
send hr-request "X-HR-Key: $intake" '{"request_id": "q3", "employee_id": "E999", "message": "hi"}'
expect "unknown employee" 502 "could not process"
echo "smoke test passed"
