# shellcheck shell=bash
# shellcheck disable=SC2034  # the RT_* settings are set here and used by the scripts that source this file
# Shared by bin/start and bin/sign-in (sourced, never executed). Every setting is an environment variable
# named MALRUNAR_RUSTY_TEAMS_*; see ../README.md.

RT_ROOT="${RT_ROOT:-/opt/malrunar/rusty-teams}"
RT_BACKEND="$RT_ROOT/bin/web-backend"
# Exit status for "this image or its settings cannot run the component" (sysexits EX_CONFIG).
RT_EX_CONFIG=78
RT_DESKTOP_HINT='the browser comes from desktop-base: add COPY --link --from=ghcr.io/iarnvidr/desktop-base:<tag> / / to the image (or point MALRUNAR_RUSTY_TEAMS_BROWSER at a Firefox or Chromium)'
RT_MIN_TOKEN_LENGTH=24

rt_log() { printf 'malrunar-rusty-teams: %s\n' "$*" >&2; }
rt_die() { local status="$1"; shift; rt_log "$*"; exit "$status"; }

# Re-run the calling script as the user that owns the browser profile (when it starts as root, the usual case
# under supervisord): the profile holds the Teams sign-in, so the sign-in and the service must be the same user.
rt_drop_privileges() {
    local self="$1"; shift
    [ "$(id -u)" = 0 ] || return 0
    [ "${MALRUNAR_RUSTY_TEAMS_ALLOW_ROOT:-0}" != 1 ] || return 0
    local user="${MALRUNAR_RUSTY_TEAMS_USER:-}"
    [ -n "$user" ] || rt_die "$RT_EX_CONFIG" 'started as root: set MALRUNAR_RUSTY_TEAMS_USER to the user that owns the browser profile (create that user in your own image layer). MALRUNAR_RUSTY_TEAMS_ALLOW_ROOT=1 runs it as root on purpose'
    id -u "$user" >/dev/null 2>&1 || rt_die "$RT_EX_CONFIG" "MALRUNAR_RUSTY_TEAMS_USER='$user' does not exist in this image (create the user in your own image layer)"
    command -v setpriv >/dev/null 2>&1 || rt_die "$RT_EX_CONFIG" "setpriv (util-linux) is needed to switch to '$user'. $RT_DESKTOP_HINT"
    local home
    home="$(getent passwd "$user" | cut -d: -f6)"
    HOME="$home" USER="$user" LOGNAME="$user" exec setpriv \
        --reuid="$(id -u "$user")" --regid="$(id -g "$user")" --init-groups -- "$self" "$@"
}

rt_require_backend() {
    [ -x "$RT_BACKEND" ] || rt_die "$RT_EX_CONFIG" "$RT_BACKEND is missing or not executable (an incomplete copy of the component?)"
}

# Settings every command needs: the data directory (profile of the managed browser) and the browser.
rt_load_common_settings() {
    RT_DATA_DIR="${MALRUNAR_RUSTY_TEAMS_DATA_DIR:-}"
    [ -n "$RT_DATA_DIR" ] || rt_die "$RT_EX_CONFIG" 'MALRUNAR_RUSTY_TEAMS_DATA_DIR is not set: the directory that holds the managed browser and its signed-in profile'
    RT_BROWSER="${MALRUNAR_RUSTY_TEAMS_BROWSER:-/opt/malrunar/firefox/firefox}"
    if [ ! -x "$RT_BROWSER" ]; then
        if [ -n "${MALRUNAR_RUSTY_TEAMS_BROWSER:-}" ]; then
            rt_die "$RT_EX_CONFIG" "MALRUNAR_RUSTY_TEAMS_BROWSER='$RT_BROWSER' is not an executable browser"
        fi
        rt_die "$RT_EX_CONFIG" "no browser at $RT_BROWSER: $RT_DESKTOP_HINT"
    fi
    RT_PROFILE_DIR="${MALRUNAR_RUSTY_TEAMS_PROFILE_DIR:-}"
    RT_DEBUG_PORT="${MALRUNAR_RUSTY_TEAMS_DEBUG_PORT:-}"
    if [ -n "$RT_DEBUG_PORT" ]; then
        case "$RT_DEBUG_PORT" in ''|*[!0-9]*) rt_die "$RT_EX_CONFIG" "MALRUNAR_RUSTY_TEAMS_DEBUG_PORT='$RT_DEBUG_PORT' is not a port number" ;; esac
    fi
    umask 077
}

# The arguments of the managed browser, one per line in RT_BROWSER_ARGS.
rt_browser_args() {
    RT_BROWSER_ARGS=(--launch --data-dir "$RT_DATA_DIR" --browser "$RT_BROWSER")
    [ -z "$RT_PROFILE_DIR" ] || RT_BROWSER_ARGS+=(--profile-dir "$RT_PROFILE_DIR")
    [ -z "$RT_DEBUG_PORT" ] || RT_BROWSER_ARGS+=(--debug-port "$RT_DEBUG_PORT")
}

# The backend reads WEB_BACKEND_* variables as flags; anything inherited must not change what the
# MALRUNAR_RUSTY_TEAMS_* settings decided.
rt_clean_environment() {
    local name
    for name in $(compgen -e | grep '^WEB_BACKEND_' || true); do unset "$name"; done
}
