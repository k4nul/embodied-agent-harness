#!/usr/bin/env bash
# Runnable API examples for a local simulator gateway.
# Safety endpoints are skipped unless EAH_RUN_SAFETY_DEMO=1 because E-Stop latches sim-01.
set -euo pipefail

base_url="${EAH_BASE_URL:-http://127.0.0.1:8000}"
device_id="${EAH_DEVICE_ID:-sim-01}"
declare -a auth_args=()
if [[ -n "${EAH_API_TOKEN:-}" ]]; then
  auth_args=(-H "Authorization: Bearer ${EAH_API_TOKEN}")
fi

new_key() {
  python3 -c 'import uuid; print(uuid.uuid4())'
}

command_body() {
  EAH_BODY_DEVICE="${device_id}" EAH_BODY_TEXT="$1" EAH_BODY_KEY="$2" python3 -c \
    'import json, os; print(json.dumps({"device_id": os.environ["EAH_BODY_DEVICE"], "text": os.environ["EAH_BODY_TEXT"], "locale": "ko-KR", "idempotency_key": os.environ["EAH_BODY_KEY"]}, ensure_ascii=False))'
}

json_post() {
  local endpoint="$1"
  local body="$2"
  curl --fail-with-body --silent --show-error \
    "${auth_args[@]}" \
    -H 'Content-Type: application/json' \
    --data-binary "$body" \
    -- "${base_url}${endpoint}"
}

curl --fail --silent --show-error "${auth_args[@]}" -- "${base_url}/health"
curl --fail --silent --show-error "${auth_args[@]}" -- "${base_url}/ready"
curl --fail --silent --show-error \
  "${auth_args[@]}" \
  -- "${base_url}/api/v1/capabilities"
curl --fail --silent --show-error \
  "${auth_args[@]}" \
  -- "${base_url}/api/v1/devices/${device_id}/state"

led_key="$(new_key)"
led_body="$(command_body 'LED 켜줘' "${led_key}")"
json_post "/api/v1/commands/text" "${led_body}"

servo_key="$(new_key)"
servo_body="$(command_body '서보를 45도로 움직여' "${servo_key}")"
servo_response="$(json_post "/api/v1/commands/text" "${servo_body}")"

# Print only a non-secret summary; never put the confirmation token in a URL or log.
python3 -c \
  'import json, sys; d=json.load(sys.stdin); print({"action_id": d["action_id"], "status": d["status"], "expires_at": d["confirmation"]["expires_at"]})' \
  <<<"${servo_response}"

read -r action_id confirmation_token < <(
  python3 -c \
    'import json, sys; d=json.load(sys.stdin); print(d["action_id"], d["confirmation"]["token"])' \
    <<<"${servo_response}"
)
confirmation_body="$(EAH_CONFIRMATION_TOKEN="${confirmation_token}" python3 -c \
  'import json, os; print(json.dumps({"token": os.environ["EAH_CONFIRMATION_TOKEN"]}))')"
json_post "/api/v1/actions/${action_id}/confirm" "${confirmation_body}"
unset confirmation_token confirmation_body servo_response servo_body led_body

# Server-Sent Events stream; interrupt it with Ctrl-C.
# curl --no-buffer "${auth_args[@]}" "${base_url}/api/v1/events"

# Voice upload example:
# curl --fail-with-body "${auth_args[@]}" \
#   -H "Idempotency-Key: $(new_key)" \
#   -F "device_id=${device_id}" \
#   -F 'locale=ko-KR' \
#   -F 'audio=@sample.wav;type=audio/wav' \
#   "${base_url}/api/v1/commands/voice"

if [[ "${EAH_RUN_SAFETY_DEMO:-0}" == "1" ]]; then
  curl --fail-with-body --silent --show-error \
    "${auth_args[@]}" \
    -X POST \
    -- "${base_url}/api/v1/devices/${device_id}/stop"
  curl --fail-with-body --silent --show-error \
    "${auth_args[@]}" \
    -X POST \
    -- "${base_url}/api/v1/devices/${device_id}/emergency-stop"
fi
