#!/usr/bin/env bash
# Smoke test for the teams-call component: scripts/smoke.sh teams-call [image-ref]
# The component is FROM scratch, so it is checked from its file list, then copied into a bare pinned Ubuntu image with its
# declared runtime, where the Python and Node tests run as an unprivileged user. Needs the node component: $NODE_REF,
# else the local tag scripts/build.sh created.
set -euo pipefail
image="${1:?usage: smoke.sh <image-ref>}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../.." && pwd)"
fail() { echo "teams-call smoke failed: $*" >&2; exit 1; }
tool="$root/scripts/malrunar_image.py"
pin() { python3 "$tool" pins --all teams-call | sed -n "s/^$1=//p"; }
ubuntu_image="$(pin UBUNTU_IMAGE)"
apt_snapshot="$(pin APT_SNAPSHOT)"
[ -n "$ubuntu_image" ] && [ -n "$apt_snapshot" ] || fail 'UBUNTU_IMAGE or APT_SNAPSHOT pin missing'
node_ref="${NODE_REF:-malrunar/node:h-$(python3 "$tool" hash node)}"
docker image inspect "$node_ref" >/dev/null 2>&1 || fail "image $node_ref is not available (scripts/build.sh node --load, or set NODE_REF)"

work="$(mktemp -d)"
cid=""
consumer="malrunar-test/teams-call-consumer:$$"
cleanup() {
    [ -z "$cid" ] || docker rm -f "$cid" >/dev/null 2>&1 || true
    docker rmi -f "$consumer" >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT

echo '== files: only /opt/malrunar/teams-call and the supervisord fragment, no entrypoint'
cid="$(docker create "$image" /unused)"
docker export "$cid" | tar -t > "$work/files.txt"
docker rm -f "$cid" >/dev/null; cid=""
outside="$(grep -v '^opt/malrunar/teams-call\(/\|$\)' "$work/files.txt" | grep -v '^opt/$\|^opt/malrunar/$\|^\.dockerenv$\|^dev/\|^etc/hostname$\|^etc/hosts$\|^etc/mtab$\|^etc/resolv.conf$\|^proc/\|^sys/\|^dev$\|^etc/$\|^proc$\|^sys$\|^etc/supervisor/$\|^etc/supervisor/conf.d/$\|^etc/supervisor/conf.d/malrunar-teams-call.conf$' || true)"
[ -z "$outside" ] || fail "files outside /opt/malrunar/teams-call: $outside"
for f in LICENSE README.md server.py native-host.py package.py teams-call.xpi bin/malrunar-teams-call docs/design.md \
    extension/manifest.json share/malrunar_teams_call.json share/policies.json.example share/Dockerfile.example; do
    grep -qx "opt/malrunar/teams-call/$f" "$work/files.txt" || fail "opt/malrunar/teams-call/$f is missing"
done
grep -qx 'etc/supervisor/conf.d/malrunar-teams-call.conf' "$work/files.txt" || fail 'the supervisord fragment is missing'
if grep -q '/test/\|__pycache__' "$work/files.txt"; then fail 'tests or bytecode are in the component'; fi
test -z "$(docker image inspect --format '{{range .Config.Entrypoint}}{{.}}{{end}}' "$image")" || fail 'component image sets an entrypoint'

echo '== consumer'
docker build --progress=plain --tag "$consumer" --build-arg "TEAMS_CALL_IMAGE=$image" --build-arg "NODE_REF=$node_ref" \
    --build-arg "UBUNTU_IMAGE=$ubuntu_image" --build-arg "APT_SNAPSHOT=$apt_snapshot" \
    "$here/consumer" > "$work/build.log" 2>&1 || { tail -n 40 "$work/build.log" >&2; fail 'the test consumer image does not build'; }
run() { timeout -k 10 300 docker run --rm --entrypoint '' "$@"; }
launcher=/opt/malrunar/teams-call/bin/malrunar-teams-call

echo '== configuration errors are status 78 and name the setting'
expect78() { # <word the message must contain> <docker run arguments...>
    local word="$1" out status; shift
    set +e; out="$(run "$@" 2>&1)"; status=$?; set -e
    [ "$status" -eq 78 ] || fail "expected status 78 for $word, got $status: $out"
    printf '%s' "$out" | grep -q "$word" || fail "the message does not name $word: $out"
}
expect78 MALRUNAR_TEAMS_CALL_USER --user 0 "$consumer" "$launcher"
expect78 MALRUNAR_TEAMS_CALL_SOCKET -e MALRUNAR_TEAMS_CALL_SOCKET=relative.sock "$consumer" "$launcher"
expect78 MALRUNAR_TEAMS_CALL_PYTHON -e MALRUNAR_TEAMS_CALL_PYTHON=/no/such/python "$consumer" "$launcher"
run -e MALRUNAR_TEAMS_CALL_ENABLED=0 "$consumer" "$launcher" >/dev/null 2>&1 || fail 'ENABLED=0 did not exit with status 0'

echo '== started as root: switches user, creates the socket directory, serves'
run --user 0 -e MALRUNAR_TEAMS_CALL_USER=nobody -e MALRUNAR_TEAMS_CALL_SOCKET=/run/teams-call/control.sock "$consumer" bash -c '
    '"$launcher"' & pid=$!
    for _ in $(seq 100); do [ -S /run/teams-call/control.sock ] && break; sleep 0.1; done
    [ "$(stat -c "%U %a" /run/teams-call/control.sock)" = "nobody 600" ]
    [ "$(stat -c "%U %a" /run/teams-call)" = "nobody 700" ]
    setpriv --reuid=nobody --regid=nogroup --clear-groups python3 -c "
import http.client, socket
c = http.client.HTTPConnection(\"localhost\")
c.sock = socket.socket(socket.AF_UNIX); c.sock.connect(\"/run/teams-call/control.sock\")
c.request(\"GET\", \"/health\"); assert c.getresponse().status == 200
"
    kill $pid' || fail 'the broker did not serve as the named user'

echo '== unit tests (as nobody)'
tests=/opt/malrunar/teams-call/test
run -v "$here:$tests:ro" -e MALRUNAR_TEAMS_CALL_REQUIRE_UNIX_SOCKET_TESTS=1 -e PYTHONDONTWRITEBYTECODE=1 "$consumer" \
    bash -c "python3 -B -m unittest discover -s $tests -p 'test_*.py' && node --test $tests/*.test.mjs" 2>&1 | tail -n 40 || fail 'unit tests'
echo 'teams-call smoke passed'
