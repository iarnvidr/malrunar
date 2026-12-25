#!/usr/bin/env bash
# Smoke test for the rusty-teams component: scripts/smoke.sh rusty-teams [image-ref]
# The component is FROM scratch, so it is checked from its file list and then exercised the way a consumer
# uses it: copied into an image built on desktop-base (test/consumer). It enforces the declared dependency:
# without desktop-base `start` and `sign-in` fail with status 78 and a message that names it. It checks the
# files and licences, that the backend binary finds all its shared libraries, that every setting that has no
# default is reported by name, that a start without a signed-in profile fails cleanly, and that the backend
# attached to a DevTools endpoint without a Teams tab answers /bridge/health behind the shared secret, has
# no snapshot, and reports no calls. It also checks the call and mirror settings of `start`.
# It never signs in to anything and never starts a real Teams session.
#
# Needs an image of desktop-base: $DESKTOP_BASE_REF, else the local tag scripts/build.sh created.
set -euo pipefail
image="${1:?usage: smoke.sh <image-ref>}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../.." && pwd)"
fail() { echo "rusty-teams smoke failed: $*" >&2; exit 1; }
tool="$root/scripts/malrunar_image.py"
local_ref() { printf 'malrunar/%s:h-%s' "$1" "$(python3 "$tool" hash "$1")"; }
desktop_base="${DESKTOP_BASE_REF:-$(local_ref desktop-base)}"
docker image inspect "$desktop_base" >/dev/null 2>&1 || fail "image $desktop_base is not available locally (build it with scripts/build.sh desktop-base --load, or set DESKTOP_BASE_REF)"
ubuntu_image="$(python3 "$tool" pins --all rusty-teams | sed -n 's/^UBUNTU_IMAGE=//p')"
[ -n "$ubuntu_image" ] || fail 'UBUNTU_IMAGE pin missing'
upstream_commit="$(python3 "$tool" pins rusty-teams | sed -n 's/^RUSTY_TEAMS_COMMIT=//p')"
[ -n "$upstream_commit" ] || fail 'RUSTY_TEAMS_COMMIT pin missing'

work="$(mktemp -d)"
cid=""
suffix="$$"
variants=()
cleanup() {
    [ -z "$cid" ] || docker rm -f "$cid" >/dev/null 2>&1 || true
    # shellcheck disable=SC2046
    [ "${#variants[@]}" -eq 0 ] || docker rmi -f "${variants[@]}" >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT
chmod 755 "$work"

# variant <name> <base>: builds a test consumer.
variant() {
    local name="malrunar-test/rusty-teams-$1:$suffix"
    docker build --quiet --tag "$name" --build-arg "BASE=$2" --build-arg "RUSTY_TEAMS_IMAGE=$image" "$here/consumer" >/dev/null
    variants+=("$name")
    printf '%s' "$name"
}
# bounded: every container run is under timeout
run() { timeout -k 10 300 docker run --rm --entrypoint '' --user 1000:1000 -e HOME=/home/tester "$@"; }
prefix=/opt/malrunar/rusty-teams
token='smoke-test-secret-0123456789abcdef'

echo "== files: only $prefix and the supervisord fragment, with the sizes of a real build"
cid="$(docker create "$image" /unused)"
docker export "$cid" | tar -t > "$work/files.txt"
mkdir "$work/out"
docker cp "$cid:$prefix/." "$work/out/"
docker rm -f "$cid" >/dev/null; cid=""
outside="$(grep -v '^opt/malrunar/rusty-teams\(/\|$\)' "$work/files.txt" \
    | grep -v '^opt/$\|^opt/malrunar/$\|^\.dockerenv$\|^dev/\|^etc/hostname$\|^etc/hosts$\|^etc/mtab$\|^etc/resolv.conf$\|^proc/\|^sys/\|^dev$\|^etc/$\|^proc$\|^sys$' \
    | grep -v '^etc/supervisor/$\|^etc/supervisor/conf.d/$\|^etc/supervisor/conf.d/malrunar-rusty-teams.conf$' || true)"
[ -z "$outside" ] || fail "files outside $prefix and the supervisord fragment: $outside"
grep -q '^etc/supervisor/conf.d/malrunar-rusty-teams.conf$' "$work/files.txt" || fail 'the supervisord fragment is missing'
for f in bin/web-backend bin/start bin/sign-in lib/common.sh README.md LICENSE SOURCE.txt THIRD-PARTY.txt \
         licenses/rusty-teams-LICENSE licenses/libwebrtc-LICENSE.md \
         web/index.html web/web_app.js web/web_app_bg.wasm web/web_app_bg.wasm.br web/web_app_bg.wasm.gz web/NotoColorEmoji.ttf; do
    test -s "$work/out/$f" || fail "$f is missing"
done
for f in bin/web-backend bin/start bin/sign-in; do test -x "$work/out/$f" || fail "$f is not executable"; done
size() { wc -c < "$work/out/$1" | tr -d ' '; }
[ "$(size bin/web-backend)" -gt 20000000 ] || fail "web-backend is only $(size bin/web-backend) bytes"
[ "$(size web/web_app_bg.wasm)" -gt 10000000 ] || fail "web_app_bg.wasm is only $(size web/web_app_bg.wasm) bytes"
[ "$(size web/web_app_bg.wasm.br)" -lt "$(size web/web_app_bg.wasm)" ] || fail 'the brotli copy is not smaller than the module'
[ "$(size web/web_app_bg.wasm.gz)" -lt "$(size web/web_app_bg.wasm)" ] || fail 'the gzip copy is not smaller than the module'
[ "$(size web/NotoColorEmoji.ttf)" -gt 1000000 ] || fail 'the emoji font is too small'
[ "$(head -c 4 "$work/out/web/web_app_bg.wasm" | od -An -tx1 | tr -d ' \n')" = 0061736d ] || fail 'web_app_bg.wasm is not a WebAssembly module'
[ "$(head -c 4 "$work/out/bin/web-backend" | od -An -tx1 | tr -d ' \n')" = 7f454c46 ] || fail 'web-backend is not an ELF executable'
grep -q 'web_app.js' "$work/out/web/index.html" || fail 'index.html does not load web_app.js'
grep -q 'web_app_bg.wasm' "$work/out/web/web_app.js" || fail 'web_app.js does not name its module'
grep -q 'NotoColorEmoji.ttf' "$work/out/web/index.html" || fail 'index.html does not fetch the emoji font'
# every file the page can fetch is there: no stray references to a file the bundle does not hold
for f in "$work/out/web"/* "$work/out/web"/.[!.]*; do
    [ -e "$f" ] || continue
    case "$(basename "$f")" in
        index.html|web_app.js|web_app_bg.wasm|web_app_bg.wasm.br|web_app_bg.wasm.gz|NotoColorEmoji.ttf) ;;
        *) fail "unexpected file in web/: $f" ;;
    esac
done
grep -q 'Apache License' "$work/out/LICENSE" || fail 'LICENSE is not the Apache-2.0 text'
grep -q 'MIT License' "$work/out/licenses/rusty-teams-LICENSE" || fail 'the upstream licence is not the MIT text'
grep -Fq "at commit $upstream_commit (MIT)" "$work/out/SOURCE.txt" || fail 'SOURCE.txt does not name the pinned commit'
[ "$(find "$work/out/licenses/crates" -mindepth 1 -maxdepth 1 -type d | wc -l)" -gt 100 ] || fail 'the licence files of the Rust packages are missing'
[ -n "$(ls "$work/out/licenses/assets")" ] || fail 'the licences of the font and emoji assets are missing'
ls -d "$work"/out/licenses/crates/gpui-pre-* >/dev/null || fail 'the licence of the vendored GPUI code is missing'
grep -q 'gpui' "$work/out/THIRD-PARTY.txt" || fail 'THIRD-PARTY.txt does not list the vendored code'
test -z "$(docker image inspect --format '{{range .Config.Entrypoint}}{{.}}{{end}}' "$image")" || fail 'component image sets an entrypoint'
bash -n "$work/out/bin/start"; bash -n "$work/out/bin/sign-in"; bash -n "$work/out/lib/common.sh"
PAGE="$work/out/web/index.html" node --test "$here/open-chat.test.mjs" || fail 'the page does not handle the open-chat message'

echo "layout:"
(cd "$work/out" && ls -l bin web && du -sh . web licenses && wc -l THIRD-PARTY.txt)

echo '== the supervisord fragment: one program named after the component, no user, path or secret'
cid="$(docker create "$image" /unused)"
docker cp "$cid:/etc/supervisor/conf.d/malrunar-rusty-teams.conf" "$work/fragment.conf"
docker rm -f "$cid" >/dev/null; cid=""
[ "$(grep -c '^\[program:' "$work/fragment.conf")" = 1 ] || fail 'the fragment must hold exactly one program'
grep -q '^\[program:rusty-teams\]$' "$work/fragment.conf" || fail 'the program is not named rusty-teams'
grep -q '^command=/opt/malrunar/rusty-teams/bin/start$' "$work/fragment.conf" || fail 'the fragment does not run bin/start'
grep -q '^exitcodes=0$' "$work/fragment.conf" || fail 'the fragment must use exitcodes=0 so that status 78 is not retried forever'
! grep -q '^user=\|^environment=' "$work/fragment.conf" || fail 'the fragment sets a user or an environment'

echo '== dependency: without desktop-base the commands fail with status 78 and name it'
expect_status() {   # <status> <word the message must contain> <consumer> <command...> (env flags go before the consumer)
    local want="$1" word="$2"; shift 2
    local status=0 out
    out="$("$@" 2>&1)" || status=$?
    echo "$out" | head -n 5
    [ "$status" = "$want" ] || fail "'$*' should exit $want, it exited $status"
    grep -qi -- "$word" <<< "$out" || fail "the message does not name $word"
}
bare="$(variant bare "$ubuntu_image")"
expect_status 78 'desktop-base' run -e MALRUNAR_RUSTY_TEAMS_TOKEN="$token" -e MALRUNAR_RUSTY_TEAMS_DATA_DIR=/tmp/rt "$bare" $prefix/bin/start
expect_status 78 'desktop-base' run -e DISPLAY=:99 -e MALRUNAR_RUSTY_TEAMS_DATA_DIR=/tmp/rt "$bare" $prefix/bin/sign-in

echo '== the composition: desktop-base + rusty-teams (nothing else)'
full="$(variant full "$desktop_base")"
echo 'shared libraries of web-backend:'
run "$full" ldd $prefix/bin/web-backend | tee "$work/ldd.txt" | sed -n '1,60p'
if grep -q 'not found' "$work/ldd.txt"; then fail 'web-backend lacks shared libraries on desktop-base'; fi
echo '--help (the backend answers it with its usage and status 2)'
status=0; run "$full" $prefix/bin/web-backend --help > "$work/help.txt" 2>&1 || status=$?
[ "$status" = 2 ] || fail "web-backend --help should exit 2, it exited $status: $(head -c 300 "$work/help.txt")"
grep -q 'usage: web-backend' "$work/help.txt" || fail 'web-backend --help prints no usage'
grep -q 'WEB_BACKEND_TOKEN' "$work/help.txt" || fail 'the usage does not name the shared secret'
for flag in --audio-input --audio-output --camera --call-guard-url --call-guard-optional --no-mirror --mirror-chats --mirror-history-days --no-mirror-history --no-calls; do
    grep -q -- "$flag" "$work/help.txt" || fail "the usage does not mention $flag"
done
echo 'without the shared secret the backend refuses to start'
status=0; run "$full" $prefix/bin/web-backend --attach-bidi 9333 > "$work/nosecret.txt" 2>&1 || status=$?
[ "$status" = 2 ] || fail "web-backend without WEB_BACKEND_TOKEN should exit 2, it exited $status"
grep -q 'WEB_BACKEND_TOKEN is not set' "$work/nosecret.txt" || fail 'the message does not name WEB_BACKEND_TOKEN'

echo '== settings without a default are reported by name (status 78)'
expect_status 78 'MALRUNAR_RUSTY_TEAMS_TOKEN' run "$full" $prefix/bin/start
expect_status 78 'shorter than 24' run -e MALRUNAR_RUSTY_TEAMS_TOKEN=short "$full" $prefix/bin/start
expect_status 78 'MALRUNAR_RUSTY_TEAMS_DATA_DIR' run -e MALRUNAR_RUSTY_TEAMS_TOKEN="$token" "$full" $prefix/bin/start
expect_status 78 'MALRUNAR_RUSTY_TEAMS_DATA_DIR' run -e DISPLAY=:99 "$full" $prefix/bin/sign-in
expect_status 78 'MALRUNAR_RUSTY_TEAMS_BROWSER' run -e MALRUNAR_RUSTY_TEAMS_TOKEN="$token" -e MALRUNAR_RUSTY_TEAMS_DATA_DIR=/tmp/rt -e MALRUNAR_RUSTY_TEAMS_BROWSER=/nonexistent/browser "$full" $prefix/bin/start
expect_status 78 'MALRUNAR_RUSTY_TEAMS_CALLS' run -e MALRUNAR_RUSTY_TEAMS_TOKEN="$token" -e MALRUNAR_RUSTY_TEAMS_DATA_DIR=/tmp/rt -e MALRUNAR_RUSTY_TEAMS_CALLS=maybe "$full" $prefix/bin/start
expect_status 78 'DISPLAY' run -e MALRUNAR_RUSTY_TEAMS_DATA_DIR=/tmp/rt "$full" $prefix/bin/sign-in
base=(-e MALRUNAR_RUSTY_TEAMS_TOKEN="$token" -e MALRUNAR_RUSTY_TEAMS_DATA_DIR=/tmp/rt)
expect_status 78 'MALRUNAR_RUSTY_TEAMS_RING' run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_RING=2 "$full" $prefix/bin/start
expect_status 78 'MALRUNAR_RUSTY_TEAMS_MIRROR' run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_MIRROR=maybe "$full" $prefix/bin/start
expect_status 78 'MALRUNAR_RUSTY_TEAMS_MIRROR_HISTORY' run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_MIRROR_HISTORY=never "$full" $prefix/bin/start
expect_status 78 'MALRUNAR_RUSTY_TEAMS_MIRROR_CHATS' run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_MIRROR_CHATS=0 "$full" $prefix/bin/start
expect_status 78 'MALRUNAR_RUSTY_TEAMS_MIRROR_CHATS' run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_MIRROR_CHATS=201 "$full" $prefix/bin/start
expect_status 78 'MALRUNAR_RUSTY_TEAMS_MIRROR_CHATS' run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_MIRROR_CHATS=many "$full" $prefix/bin/start
expect_status 78 'MALRUNAR_RUSTY_TEAMS_MIRROR_HISTORY_DAYS' run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_MIRROR_HISTORY_DAYS=soon "$full" $prefix/bin/start
expect_status 78 'MALRUNAR_RUSTY_TEAMS_MIRROR_HISTORY_DAYS' run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_MIRROR_HISTORY_DAYS=-5 "$full" $prefix/bin/start
expect_status 78 'MALRUNAR_RUSTY_TEAMS_CALL_GUARD_OPTIONAL' run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_CALL_GUARD_OPTIONAL=yes "$full" $prefix/bin/start
expect_status 78 'needs MALRUNAR_RUSTY_TEAMS_CALL_GUARD_URL' run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_CALL_GUARD_OPTIONAL=1 "$full" $prefix/bin/start
expect_status 78 'MALRUNAR_RUSTY_TEAMS_CALL_GUARD_URL' run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_CALL_GUARD_URL=https://127.0.0.1:9/ "$full" $prefix/bin/start
echo 'the backend serves loopback only'
expect_status 2 'loopback' run -e MALRUNAR_RUSTY_TEAMS_TOKEN="$token" -e MALRUNAR_RUSTY_TEAMS_DATA_DIR=/tmp/rt -e MALRUNAR_RUSTY_TEAMS_LISTEN=0.0.0.0:7721 "$full" $prefix/bin/start
echo 'MALRUNAR_RUSTY_TEAMS_ENABLED=0 starts nothing'
run -e MALRUNAR_RUSTY_TEAMS_ENABLED=0 "$full" $prefix/bin/start || fail 'ENABLED=0 should exit 0'

echo '== started as root: the user must be named, and the program runs as that user'
status=0
out="$(timeout -k 10 300 docker run --rm --entrypoint '' -e MALRUNAR_RUSTY_TEAMS_TOKEN="$token" -e MALRUNAR_RUSTY_TEAMS_DATA_DIR=/tmp/rt "$full" $prefix/bin/start 2>&1)" || status=$?
[ "$status" = 78 ] || fail "as root without a user the command should exit 78, it exited $status"
grep -q 'MALRUNAR_RUSTY_TEAMS_USER' <<< "$out" || fail 'the message does not name MALRUNAR_RUSTY_TEAMS_USER'
status=0
out="$(timeout -k 10 300 docker run --rm --entrypoint '' -e MALRUNAR_RUSTY_TEAMS_USER=nobody-here -e MALRUNAR_RUSTY_TEAMS_TOKEN="$token" -e MALRUNAR_RUSTY_TEAMS_DATA_DIR=/tmp/rt "$full" $prefix/bin/start 2>&1)" || status=$?
[ "$status" = 78 ] && grep -q 'does not exist' <<< "$out" || fail 'a missing user was accepted or the message is unclear'

echo '== a start without a signed-in profile fails cleanly (status 3, a message that points at the sign-in)'
for who in user root; do
    flags=(--user 1000:1000)
    [ "$who" = user ] || flags=(-e MALRUNAR_RUSTY_TEAMS_USER=tester)
    status=0
    out="$(timeout -k 10 300 docker run --rm --entrypoint '' "${flags[@]}" -e HOME=/home/tester \
        -e MALRUNAR_RUSTY_TEAMS_TOKEN="$token" -e MALRUNAR_RUSTY_TEAMS_DATA_DIR=/tmp/rt-empty -e MALRUNAR_RUSTY_TEAMS_CALLS=0 \
        "$full" bash -c "$prefix/bin/start; status=\$?; echo \"owner of the data directory: \$(stat -c %U /tmp/rt-empty)\"; exit \$status" 2>&1)" || status=$?
    echo "$out" | head -n 6
    [ "$status" = 3 ] || fail "start without a profile ($who) should exit 3, it exited $status"
    grep -q 'web-backend: ' <<< "$out" || fail "the message of start ($who) does not come from the backend"
    grep -qE 'no browser profile|no usable browser' <<< "$out" || fail "the message of start ($who) does not say that there is no profile"
    grep -q 'owner of the data directory: tester' <<< "$out" || fail "the data directory is not owned by the desktop user ($who)"
done

echo '== the call and mirror settings reach the backend as its flags (a start without a profile gets as far as the backend, which parses them first)'
# Without audio devices the calls are off by choice, with a message; the settings are then still accepted.
status=0
out="$(run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_MIRROR_CHATS=30 -e MALRUNAR_RUSTY_TEAMS_MIRROR_HISTORY_DAYS=90 "$full" $prefix/bin/start 2>&1)" || status=$?
echo "$out" | head -n 4
[ "$status" = 3 ] || fail "start without devices and without a profile should exit 3, it exited $status"
grep -q 'starting without calls' <<< "$out" || fail 'without an audio device the start does not say that calls are off'
# With devices, a camera, a guard, and the history switched off.
status=0
out="$(run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_AUDIO_INPUT=call_in -e MALRUNAR_RUSTY_TEAMS_AUDIO_OUTPUT=call_out -e MALRUNAR_RUSTY_TEAMS_CAMERA=off \
    -e MALRUNAR_RUSTY_TEAMS_CALL_GUARD_URL=http://127.0.0.1:9/busy -e MALRUNAR_RUSTY_TEAMS_CALL_GUARD_OPTIONAL=1 \
    -e MALRUNAR_RUSTY_TEAMS_MIRROR_HISTORY=0 "$full" $prefix/bin/start 2>&1)" || status=$?
echo "$out" | head -n 4
[ "$status" = 3 ] || fail "start with devices and without a profile should exit 3, it exited $status"
! grep -q 'starting without calls' <<< "$out" || fail 'with audio devices the start still says that calls are off'
# The mirror switched off, and an explicit CALLS=0 wins over the devices.
status=0
out="$(run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_MIRROR=0 -e MALRUNAR_RUSTY_TEAMS_CALLS=0 -e MALRUNAR_RUSTY_TEAMS_AUDIO_INPUT=call_in "$full" $prefix/bin/start 2>&1)" || status=$?
[ "$status" = 3 ] || fail "start with the mirror off and without a profile should exit 3, it exited $status"
# The backend itself refuses a guard that is not on loopback.
expect_status 2 '' run "${base[@]}" -e MALRUNAR_RUSTY_TEAMS_AUDIO_INPUT=call_in -e MALRUNAR_RUSTY_TEAMS_CALL_GUARD_URL=http://guard.example.invalid:9/busy "$full" $prefix/bin/start

echo '== the backend attached to a browser without a Teams tab answers /bridge/health behind the secret'
run -v "$here:$prefix/test:ro" "$full" $prefix/test/e2e/health.sh || fail 'health test'

echo 'rusty-teams smoke passed'
