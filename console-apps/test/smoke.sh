#!/usr/bin/env bash
# Smoke test for the console-apps component: scripts/smoke.sh console-apps [image-ref]
# The component is FROM scratch, so it is checked from its file list, then run the way a consumer uses it: copied
# into the bare pinned Ubuntu image with python3 and aiohttp (test/consumer), no host console and no other
# component. Its unit tests (stdlib unittest, with stand-in host modules from test/fakehost) run there.
set -euo pipefail
image="${1:?usage: smoke.sh <image-ref>}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../.." && pwd)"
fail() { echo "console-apps smoke failed: $*" >&2; exit 1; }
pin() { python3 "$root/scripts/malrunar_image.py" pins --all console-apps | sed -n "s/^$1=//p"; }
ubuntu_image="$(pin UBUNTU_IMAGE)"
apt_snapshot="$(pin APT_SNAPSHOT)"
[ -n "$ubuntu_image" ] && [ -n "$apt_snapshot" ] || fail 'UBUNTU_IMAGE or APT_SNAPSHOT pin missing'

work="$(mktemp -d)"
cid=""
consumer="malrunar-test/console-apps-consumer:$$"
cleanup() {
    [ -z "$cid" ] || docker rm -f "$cid" >/dev/null 2>&1 || true
    docker rmi -f "$consumer" >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT

echo '== files: only /opt/malrunar/console-apps, no entrypoint, nothing for supervisord'
cid="$(docker create "$image" /unused)"
docker export "$cid" | tar -t > "$work/files.txt"
docker rm -f "$cid" >/dev/null; cid=""
outside="$(grep -v '^opt/malrunar/console-apps\(/\|$\)' "$work/files.txt" | grep -v '^opt/$\|^opt/malrunar/$\|^\.dockerenv$\|^dev/\|^etc/hostname$\|^etc/hosts$\|^etc/mtab$\|^etc/resolv.conf$\|^proc/\|^sys/\|^dev$\|^etc/$\|^proc$\|^sys$' || true)"
[ -z "$outside" ] || fail "files outside /opt/malrunar/console-apps: $outside"
for f in LICENSE README.md manifest.json flectar.py flectar_jmap.py flectar_caldav.py flectar_mirror.py rteams.py bundle_serve.py console_apps_host.py cache_mcp.py flectar_files.py; do
    grep -qx "opt/malrunar/console-apps/$f" "$work/files.txt" || fail "opt/malrunar/console-apps/$f is missing"
done
extra="$(grep -v '/$' "$work/files.txt" | grep '^opt/malrunar/console-apps/' | sed 's|^opt/malrunar/console-apps/||' | sort | grep -vxE 'LICENSE|README.md|manifest.json|flectar.py|flectar_jmap.py|flectar_caldav.py|flectar_mirror.py|rteams.py|bundle_serve.py|console_apps_host.py|cache_mcp.py|flectar_files.py' || true)"
[ -z "$extra" ] || fail "unexpected files in the component: $extra"
if grep -q 'supervisor' "$work/files.txt"; then fail 'the component ships a supervisord fragment; it starts nothing'; fi
test -z "$(docker image inspect --format '{{range .Config.Entrypoint}}{{.}}{{end}}' "$image")" \
    || fail 'component image sets an entrypoint'

echo '== consumer: the bare Ubuntu image with python3 and aiohttp, plus the component'
docker build --progress=plain --tag "$consumer" \
    --build-arg "CONSOLE_APPS_IMAGE=$image" --build-arg "UBUNTU_IMAGE=$ubuntu_image" --build-arg "APT_SNAPSHOT=$apt_snapshot" \
    "$here/consumer" > "$work/build.log" 2>&1 || { grep -E 'Err|W: |E: |Ign|Get:|Hit:|snapshot|ca-cert' "$work/build.log" | head -n 60 >&2; tail -n 20 "$work/build.log" >&2; fail 'the test consumer image does not build'; }
run() { timeout -k 10 300 docker run --rm --entrypoint '' "$@"; }

echo '== the host is not in the image: the host modules cannot be imported without the stand-ins'
run "$consumer" python3 -I -c '
import importlib.util, sys
sys.path.insert(0, "/opt/malrunar/console-apps")
for name in ("pwa", "mail", "users", "teams", "teams_call", "teams_media", "app"):
    assert importlib.util.find_spec(name) is None, name + " is importable: the component must not carry host code"
' || fail 'a host module is present in the test image'

echo '== manifest: every module with its sha256, and the modules compile'
run "$consumer" python3 -I -c '
import hashlib, json, py_compile, sys
base = "/opt/malrunar/console-apps/"
manifest = json.load(open(base + "manifest.json"))
assert manifest["component"] == "console-apps" and manifest["hostInterface"] == 1, manifest
for entry in manifest["files"]:
    digest = hashlib.sha256(open(base + entry["name"], "rb").read()).hexdigest()
    assert digest == entry["sha256"], entry["name"]
    py_compile.compile(base + entry["name"], cfile="/tmp/x.pyc", doraise=True)
print(len(manifest["files"]), "modules match the manifest")
' || fail 'manifest or compile check'

echo '== unit tests (as nobody, with the stand-in host modules of test/fakehost)'
run -v "$here:/test:ro" -e MALRUNAR_CONSOLE_APPS_CODE=/opt/malrunar/console-apps -e PYTHONDONTWRITEBYTECODE=1 "$consumer" \
    python3 -B -m unittest discover -v -s /test -p 'test_*.py' 2>&1 | tail -n 25 || fail 'unit tests'
echo 'console-apps smoke passed'
