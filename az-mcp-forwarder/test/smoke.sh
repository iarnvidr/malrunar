#!/usr/bin/env bash
# Smoke test for the az-mcp-forwarder component: scripts/smoke.sh az-mcp-forwarder [image-ref]
# The component is FROM scratch, so it is checked from its file list, then run the way a consumer uses it: copied into the
# bare pinned Ubuntu image with a fake `az` (test/consumer). The behaviour against an endpoint is covered by the cargo tests
# (test/stdio.rs), which the image build runs.
set -euo pipefail
image="${1:?usage: smoke.sh <image-ref>}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../.." && pwd)"
fail() { echo "az-mcp-forwarder smoke: $*" >&2; exit 1; }
ubuntu_image="$(sed -n 's/^UBUNTU_IMAGE=//p' "$root/pins.env")"
version="$(sed -n 's/^VERSION=//p' "$here/../pins.env")"
[ -n "$ubuntu_image" ] && [ -n "$version" ] || fail 'UBUNTU_IMAGE or VERSION pin missing'

work="$(mktemp -d)"
cid=""
consumer="malrunar-test/az-mcp-forwarder-consumer:$$"
cleanup() {
    [ -z "$cid" ] || docker rm -f "$cid" >/dev/null 2>&1 || true
    docker rmi -f "$consumer" >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT

echo '== files: only /opt/malrunar/az-mcp-forwarder, no entrypoint'
cid="$(docker create "$image" /unused)"
docker export "$cid" | tar -t > "$work/files.txt"
docker rm -f "$cid" >/dev/null; cid=""
outside="$(grep -v '^opt/malrunar/az-mcp-forwarder\(/\|$\)' "$work/files.txt" | grep -v '^opt/$\|^opt/malrunar/$\|^\.dockerenv$\|^dev/\|^etc/hostname$\|^etc/hosts$\|^etc/mtab$\|^etc/resolv.conf$\|^proc/\|^sys/\|^dev$\|^etc/$\|^proc$\|^sys$' || true)"
[ -z "$outside" ] || fail "files outside /opt/malrunar/az-mcp-forwarder: $outside"
for f in bin/az-mcp-forwarder README.md LICENSE SOURCE.txt THIRD-PARTY.txt licenses/musl-MIT.txt; do
    grep -qx "opt/malrunar/az-mcp-forwarder/$f" "$work/files.txt" || fail "opt/malrunar/az-mcp-forwarder/$f is missing"
done
grep -q '^opt/malrunar/az-mcp-forwarder/licenses/crates/rmcp-' "$work/files.txt" || fail 'the crate licence files are missing'
if grep -q '/test/' "$work/files.txt"; then fail 'tests are in the component'; fi
test -z "$(docker image inspect --format '{{range .Config.Entrypoint}}{{.}}{{end}}' "$image")" \
    || fail 'component image sets an entrypoint'

echo '== consumer: the bare Ubuntu image with a fake az, plus the component'
docker build --progress=plain --tag "$consumer" \
    --build-arg "AZ_MCP_FORWARDER_IMAGE=$image" --build-arg "UBUNTU_IMAGE=$ubuntu_image" \
    "$here/consumer" > "$work/build.log" 2>&1 || { tail -n 40 "$work/build.log" >&2; fail 'consumer build failed'; }

bin=/opt/malrunar/az-mcp-forwarder/bin/az-mcp-forwarder
prefix=MALRUNAR_AZ_MCP_FORWARDER_
# A closed loopback port: nothing answers, and there is no network in the container anyway.
settings=(-e "${prefix}URL=https://127.0.0.1:9/api/mcp" -e "${prefix}TENANT=tenant.example.invalid" -e "${prefix}AUDIENCE=api://main.example.invalid")

echo '== without settings: status 78 and the name of the missing setting'
status=0
docker run --rm --network none "$consumer" "$bin" < /dev/null > "$work/out" 2> "$work/err" || status=$?
[ "$status" = 78 ] || fail "unconfigured binary returned $status, expected 78"
grep -q "${prefix}URL" "$work/err" || fail 'the missing setting is not named'
[ ! -s "$work/out" ] || fail 'a configuration error wrote to stdout'

call() { # <extra docker args...>: initialize, then one tools/call, with stdin held open until both are answered
    {
        printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"1"}}}'
        printf '%s\n' '{"jsonrpc":"2.0","method":"notifications/initialized"}'
        printf '%s\n' '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"anything","arguments":{}}}'
        sleep 5
    } | timeout 60 docker run -i --rm --network none "${settings[@]}" "$@" "$consumer" "$bin" > "$work/out" 2> "$work/err" \
        || { cat "$work/err" >&2; fail 'the session failed'; }
}

echo '== a session: initialize is answered locally; an unreachable endpoint and a missing sign-in are tool errors'
call
grep -q "\"name\":\"az-mcp-forwarder\",\"version\":\"$version\"" "$work/out" || { cat "$work/out" >&2; fail 'wrong serverInfo'; }
grep -q 'upstream_unavailable: ' "$work/out" || { cat "$work/out" >&2; fail 'no upstream_unavailable'; }
call -e FAKE_AZ_SIGNED_OUT=1
grep -q 'signed_out: ' "$work/out" || { cat "$work/out" >&2; fail 'no signed_out'; }
if grep -q 'fake-token' "$work/out" "$work/err"; then fail 'a token was printed'; fi

echo 'az-mcp-forwarder smoke: ok'
