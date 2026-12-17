#!/usr/bin/env bash
# Runs inside the consumer image as the desktop user: the backend attached to a DevTools endpoint that has
# no Teams tab (test/e2e/fake-cdp.py), without the call engine. It must listen on loopback, refuse requests
# without the shared secret, answer /bridge/health with the protocol version and why it is not ready (the optional
# fields of newer backends, when present, say: not signed in, no calls, nothing mirrored), have no snapshot
# (404, a mirror needs the managed browser) and answer /bridge/call/state without an engine.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
backend=/opt/malrunar/rusty-teams/bin/web-backend
token='smoke-test-secret-0123456789abcdef'
work="$(mktemp -d)"
pids=()
cleanup() { [ "${#pids[@]}" -eq 0 ] || kill "${pids[@]}" 2>/dev/null || true; rm -rf "$work"; }
trap cleanup EXIT

python3 "$here/fake-cdp.py" 19222 &
pids+=($!)
for _ in $(seq 1 50); do
    curl -fsS http://127.0.0.1:19222/json/list >/dev/null 2>&1 && break
    sleep 0.2
done
curl -fsS http://127.0.0.1:19222/json/list >/dev/null || { echo 'the fake DevTools endpoint did not start' >&2; exit 1; }
WEB_BACKEND_TOKEN="$token" "$backend" --listen 127.0.0.1:7721 --attach-cdp http://127.0.0.1:19222 --no-calls 2> "$work/backend.log" &
pids+=($!)
ready=0
for _ in $(seq 1 100); do
    if curl -fsS -H "x-bridge-token: $token" http://127.0.0.1:7721/bridge/health > "$work/health.json" 2>/dev/null; then ready=1; break; fi
    kill -0 "${pids[1]}" 2>/dev/null || { cat "$work/backend.log" >&2; echo 'the backend exited' >&2; exit 1; }
    sleep 0.3
done
[ "$ready" = 1 ] || { cat "$work/backend.log" >&2; echo 'the backend did not answer /bridge/health' >&2; exit 1; }
cat "$work/health.json"; echo
grep -q '"protocol":1' "$work/health.json" || { echo 'no protocol version in the health answer' >&2; exit 1; }
grep -q 'no Teams tab open' "$work/health.json" || { echo 'the health answer does not say why the session is not ready' >&2; exit 1; }
grep -q '"ok":false' "$work/health.json" || { echo 'ok should be false without a Teams tab' >&2; exit 1; }
status="$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:7721/bridge/health)"
[ "$status" = 401 ] || { echo "a request without the secret got $status, not 401" >&2; exit 1; }
status="$(curl -s -o /dev/null -w '%{http_code}' -H 'x-bridge-token: wrong' http://127.0.0.1:7721/bridge/health)"
[ "$status" = 401 ] || { echo "a request with the wrong secret got $status, not 401" >&2; exit 1; }
python3 - "$work/health.json" <<'PY' || { echo 'the health answer has an unexpected shape' >&2; exit 1; }
import json, sys
health = json.load(open(sys.argv[1]))
assert health["ok"] is False and health["protocol"] == 1 and isinstance(health["session"], str), health
# optional fields: absent (an older backend) or the "nothing yet" values
for key, empty in (("signedIn", False), ("calls", False), ("mirrorSyncedAt", None)):
    assert key not in health or health[key] == empty, (key, health)
assert "mirror" not in health, health
PY
echo 'health ok'

get() {   # <path>: prints the status code, the body goes to $work/body
    curl -s -o "$work/body" -w '%{http_code}' -H "x-bridge-token: $token" "http://127.0.0.1:7721$1"
}
[ "$(get /bridge/snapshot/meta)" = 404 ] || { echo 'the snapshot meta should be 404 before any snapshot' >&2; exit 1; }
[ "$(get /bridge/snapshot)" = 404 ] || { echo 'the snapshot should be 404 before any snapshot' >&2; exit 1; }
status="$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:7721/bridge/snapshot/meta)"
[ "$status" = 401 ] || { echo "the snapshot meta without the secret got $status, not 401" >&2; exit 1; }
[ "$(get /bridge/call/state)" = 200 ] || { echo '/bridge/call/state should answer 200 without an engine' >&2; exit 1; }
python3 - "$work/body" <<'PY' || { echo 'the call state has an unexpected shape' >&2; exit 1; }
import json, sys
state = json.load(open(sys.argv[1]))
assert state == {"engine": False, "calls": []}, state
PY
status="$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:7721/bridge/call/state)"
[ "$status" = 401 ] || { echo "the call state without the secret got $status, not 401" >&2; exit 1; }
echo 'snapshot and call state ok'
