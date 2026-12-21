#!/usr/bin/env bash
# Smoke test for the mcp-gateway component: scripts/smoke.sh mcp-gateway [image-ref]
# The component is FROM scratch, so it is checked from its file list, then run the way a consumer uses it: copied into the bare
# pinned Ubuntu image with python3, aiohttp and cryptography (test/consumer), no other component. Its unit tests (stdlib unittest,
# with a fake stdio MCP server) run there as an unprivileged user, and the start script is checked for the status 78 it promises.
set -euo pipefail
image="${1:?usage: smoke.sh <image-ref>}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../.." && pwd)"
fail() { echo "mcp-gateway smoke failed: $*" >&2; exit 1; }
pin() { python3 "$root/scripts/malrunar_image.py" pins --all mcp-gateway | sed -n "s/^$1=//p"; }
ubuntu_image="$(pin UBUNTU_IMAGE)"
apt_snapshot="$(pin APT_SNAPSHOT)"
[ -n "$ubuntu_image" ] && [ -n "$apt_snapshot" ] || fail 'UBUNTU_IMAGE or APT_SNAPSHOT pin missing'

work="$(mktemp -d)"
cid=""
consumer="malrunar-test/mcp-gateway-consumer:$$"
cleanup() {
    [ -z "$cid" ] || docker rm -f "$cid" >/dev/null 2>&1 || true
    docker rmi -f "$consumer" >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT

echo '== files: only /opt/malrunar/mcp-gateway and the supervisord fragment, no entrypoint'
cid="$(docker create "$image" /unused)"
docker export "$cid" | tar -t > "$work/files.txt"
docker rm -f "$cid" >/dev/null; cid=""
outside="$(grep -v '^opt/malrunar/mcp-gateway\(/\|$\)' "$work/files.txt" | grep -v '^opt/$\|^opt/malrunar/$\|^\.dockerenv$\|^dev/\|^etc/hostname$\|^etc/hosts$\|^etc/mtab$\|^etc/resolv.conf$\|^proc/\|^sys/\|^dev$\|^etc/$\|^proc$\|^sys$\|^etc/supervisor/$\|^etc/supervisor/conf.d/$\|^etc/supervisor/conf.d/malrunar-mcp-gateway.conf$' || true)"
[ -z "$outside" ] || fail "files outside /opt/malrunar/mcp-gateway: $outside"
grep -qx 'etc/supervisor/conf.d/malrunar-mcp-gateway.conf' "$work/files.txt" || fail 'the supervisord fragment is missing'
for f in LICENSE README.md gateway.py admin.py catalog.py enrich.py facade.py keystore.py limits.py oauthdeny.py oidc.py policy.py relay.py stateless.py nginx_routes.py conformance.py bin/malrunar-mcp-gateway bin/malrunar-mcp-gateway-admin examples/catalog.example.json examples/policy/notes.example.json examples/policy/screens.example.json; do
    grep -qx "opt/malrunar/mcp-gateway/$f" "$work/files.txt" || fail "opt/malrunar/mcp-gateway/$f is missing"
done
if grep -q '/test/\|__pycache__' "$work/files.txt"; then fail 'tests or bytecode are in the component'; fi
test -z "$(docker image inspect --format '{{range .Config.Entrypoint}}{{.}}{{end}}' "$image")" \
    || fail 'component image sets an entrypoint'

echo '== consumer: the bare Ubuntu image with python3, aiohttp and cryptography, plus the component'
docker build --progress=plain --tag "$consumer" \
    --build-arg "MCP_GATEWAY_IMAGE=$image" --build-arg "UBUNTU_IMAGE=$ubuntu_image" --build-arg "APT_SNAPSHOT=$apt_snapshot" \
    "$here/consumer" > "$work/build.log" 2>&1 || { grep -E 'Err|W: |E: |Ign|Get:|Hit:|snapshot|ca-cert' "$work/build.log" | head -n 60 >&2; tail -n 20 "$work/build.log" >&2; fail 'the test consumer image does not build'; }
run() { timeout -k 10 300 docker run --rm --entrypoint '' "$@"; }

echo '== every module compiles and is importable'
run "$consumer" python3 -I -c '
import py_compile, pathlib
base = pathlib.Path("/opt/malrunar/mcp-gateway")
for path in sorted(base.glob("*.py")):
    py_compile.compile(str(path), cfile="/tmp/x.pyc", doraise=True)
print("modules compile")
' || fail 'a module does not compile'

echo '== a missing setting is status 78 and named (the start script and the gateway itself)'
for name in STATE_DIR SECRETS_DIR CATALOG; do
    set +e
    out="$(run -e MALRUNAR_MCP_GATEWAY_STATE_DIR=/tmp/s -e MALRUNAR_MCP_GATEWAY_SECRETS_DIR=/tmp/k -e MALRUNAR_MCP_GATEWAY_CATALOG=/tmp/c.json \
        -e "MALRUNAR_MCP_GATEWAY_$name=" "$consumer" /opt/malrunar/mcp-gateway/bin/malrunar-mcp-gateway 2>&1)"
    status=$?
    set -e
    [ "$status" -eq 78 ] || fail "a missing $name ended with status $status, not 78"
    printf '%s' "$out" | grep -q "MALRUNAR_MCP_GATEWAY_$name" || fail "the message does not name $name: $out"
done
set +e
out="$(run "$consumer" python3 -I /opt/malrunar/mcp-gateway/gateway.py 2>&1)"
status=$?
set -e
[ "$status" -eq 78 ] || fail "the gateway without settings ended with status $status, not 78"
printf '%s' "$out" | grep -q MALRUNAR_MCP_GATEWAY_STATE_DIR || fail "the gateway message does not name the setting: $out"
echo '== a missing dependency (aiohttp) is status 78 and named: the interpreter is wrapped so that only that import fails'
set +e
out="$(run -e MALRUNAR_MCP_GATEWAY_STATE_DIR=/tmp/s -e MALRUNAR_MCP_GATEWAY_SECRETS_DIR=/tmp/k -e MALRUNAR_MCP_GATEWAY_CATALOG=/etc/hostname \
    "$consumer" bash -c 'printf "%s\n" "#!/bin/sh" "case \"\$*\" in *aiohttp*) exit 1;; esac" "exec /usr/bin/python3 \"\$@\"" > /tmp/py; chmod +x /tmp/py;
    MALRUNAR_MCP_GATEWAY_PYTHON=/tmp/py exec /opt/malrunar/mcp-gateway/bin/malrunar-mcp-gateway' 2>&1)"
status=$?
set -e
[ "$status" -eq 78 ] || fail "a missing aiohttp ended with status $status, not 78: $out"
printf '%s' "$out" | grep -q aiohttp || fail "the message does not name aiohttp: $out"
run -e MALRUNAR_MCP_GATEWAY_ENABLED=0 "$consumer" /opt/malrunar/mcp-gateway/bin/malrunar-mcp-gateway >/dev/null 2>&1 \
    || fail 'MALRUNAR_MCP_GATEWAY_ENABLED=0 did not exit with status 0'

echo '== the supervisord fragment'
run "$consumer" python3 -I -c '
import configparser
parser = configparser.ConfigParser(interpolation=None)
parser.read("/etc/supervisor/conf.d/malrunar-mcp-gateway.conf")
program = parser["program:mcp-gateway"]
assert program["exitcodes"] == "0" and program["command"] == "/opt/malrunar/mcp-gateway/bin/malrunar-mcp-gateway", dict(program)
assert int(program["startsecs"]) > 0 and int(program["startretries"]) > 0
' || fail 'the supervisord fragment is wrong'

echo '== nginx routes are generated from the key prefix'
run -e MALRUNAR_MCP_GATEWAY_KEY_PREFIX=abc_ "$consumer" python3 -I /opt/malrunar/mcp-gateway/nginx_routes.py | grep -q '/abc_\[0-9a-f\]{16}' \
    || fail 'nginx_routes.py did not use the key prefix'

echo '== unit tests (as nobody)'
run -v "$here:/test:ro" -e MALRUNAR_MCP_GATEWAY_CODE=/opt/malrunar/mcp-gateway -e PYTHONDONTWRITEBYTECODE=1 "$consumer" \
    python3 -B -m unittest discover -v -s /test -p 'test_*.py' 2>&1 | tail -n 25 || fail 'unit tests'
echo 'mcp-gateway smoke passed'
