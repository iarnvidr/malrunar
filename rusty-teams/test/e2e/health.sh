#!/usr/bin/env bash
# Runs inside the consumer image as the desktop user: the backend attached to a DevTools endpoint that has
# no Teams tab (test/e2e/fake-cdp.py), without the call engine. It must listen on loopback, refuse requests
# without the shared secret and answer /bridge/health with the protocol version and why it is not ready.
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
echo 'health ok'
