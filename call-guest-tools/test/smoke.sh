#!/usr/bin/env bash
# Smoke test for the call-guest-tools component: scripts/smoke.sh call-guest-tools [image-ref]
# The component is FROM scratch, so it is checked from its file list, then run the way a consumer uses it: copied into the
# pinned Ubuntu image with python3, ffmpeg and nodejs (test/consumer). All its tests run there as an unprivileged user.
set -euo pipefail
image="${1:?usage: smoke.sh <image-ref>}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../.." && pwd)"
fail() { echo "call-guest-tools smoke failed: $*" >&2; exit 1; }
pin() { python3 "$root/scripts/malrunar_image.py" pins --all call-guest-tools | sed -n "s/^$1=//p"; }
ubuntu_image="$(pin UBUNTU_IMAGE)"
apt_snapshot="$(pin APT_SNAPSHOT)"
[ -n "$ubuntu_image" ] && [ -n "$apt_snapshot" ] || fail 'UBUNTU_IMAGE or APT_SNAPSHOT pin missing'

work="$(mktemp -d)"
cid=""
consumer="malrunar-test/call-guest-tools-consumer:$$"
cleanup() {
    [ -z "$cid" ] || docker rm -f "$cid" >/dev/null 2>&1 || true
    docker rmi -f "$consumer" >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT

echo '== files: only /opt/malrunar/call-guest-tools and the supervisord fragment, no entrypoint'
cid="$(docker create "$image" /unused)"
docker export "$cid" | tar -t > "$work/files.txt"
docker rm -f "$cid" >/dev/null; cid=""
outside="$(grep -v '^opt/malrunar/call-guest-tools\(/\|$\)' "$work/files.txt" | grep -v '^opt/$\|^opt/malrunar/$\|^\.dockerenv$\|^dev/\|^etc/hostname$\|^etc/hosts$\|^etc/mtab$\|^etc/resolv.conf$\|^proc/\|^sys/\|^dev$\|^etc/$\|^proc$\|^sys$\|^etc/supervisor/$\|^etc/supervisor/conf.d/$\|^etc/supervisor/conf.d/malrunar-call-guest-tools.conf$' || true)"
[ -z "$outside" ] || fail "files outside /opt/malrunar/call-guest-tools: $outside"
grep -qx 'etc/supervisor/conf.d/malrunar-call-guest-tools.conf' "$work/files.txt" || fail 'the supervisord fragment is missing'
for f in capture-api.py route-call-audio xrdp-audio bin/malrunar-call-guest-tools firefox-audio/manifest.json firefox-practice/manifest.json media-check/media-check.html endpoint/media-receiver systemd/media-check.service; do
    grep -qx "opt/malrunar/call-guest-tools/$f" "$work/files.txt" || fail "opt/malrunar/call-guest-tools/$f is missing"
done
if grep -q '/test/\|__pycache__' "$work/files.txt"; then fail 'tests or bytecode are in the component'; fi
test -z "$(docker image inspect --format '{{range .Config.Entrypoint}}{{.}}{{end}}' "$image")" || fail 'component image sets an entrypoint'

echo '== consumer image'
docker build --progress=plain --tag "$consumer" --build-arg "GUEST_TOOLS_IMAGE=$image" \
    --build-arg "UBUNTU_IMAGE=$ubuntu_image" --build-arg "APT_SNAPSHOT=$apt_snapshot" "$here/consumer" > "$work/build.log" 2>&1 \
    || { tail -n 40 "$work/build.log" >&2; fail 'the test consumer image does not build'; }
run() { timeout -k 10 300 docker run --rm --entrypoint '' "$@"; }

echo '== scripts parse; the launcher without a user is status 78'
run "$consumer" bash -c 'cd /opt/malrunar/call-guest-tools; for f in route-call-audio xrdp-audio bin/* endpoint/media-receiver endpoint/test-media-paths; do bash -n "$f"; done; sh -n endpoint/xrdp-auth; sh -n endpoint/xrdp-audio-tune; sh -n endpoint/xrdp-startwm.sh' || fail 'a script does not parse'
set +e
out="$(run --user 0 "$consumer" /opt/malrunar/call-guest-tools/bin/malrunar-call-guest-tools 2>&1)"
status=$?
set -e
[ "$status" -eq 78 ] || fail "the launcher without a user ended with status $status, not 78: $out"
printf '%s' "$out" | grep -q MALRUNAR_CALL_GUEST_TOOLS_USER || fail "the message does not name the setting: $out"

mounts=(-v "$here:/test:ro" -e MALRUNAR_CALL_GUEST_TOOLS_CODE=/opt/malrunar/call-guest-tools -e PYTHONDONTWRITEBYTECODE=1)
echo '== python tests (as nobody)'
run "${mounts[@]}" -e HOME=/tmp "$consumer" python3 -B -m unittest discover -s /test -p 'test*.py' 2>&1 | tail -n 40 || fail 'python tests'
echo '== add-on tests'
run "${mounts[@]}" "$consumer" bash -c 'node --test /test/firefox-audio/test_*.js' || fail 'add-on tests'
echo 'call-guest-tools smoke passed'
