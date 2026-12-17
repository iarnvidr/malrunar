# rusty-teams

[Rusty Teams](https://github.com/danieldaeschle/rusty-teams) (MIT) is a native Rust/GPUI Microsoft Teams
client. This component builds a **browser port** of it at a pinned upstream commit, as a component image:
the Teams UI runs in a web page as WebAssembly, and a native headless process, `web-backend`, holds the real
Teams session (a managed browser profile that you sign in once) and the real call engine and serves both to
the page.

**Status: experimental. The port has only run against fakes; it has never been used with a real Microsoft
tenant, and no call has been made with it.** Everything below describes what the code is built to do and what
the smoke test proves, which is that the files are there, the processes start and refuse what they should, and
the backend answers its health route.

**This talks to undocumented Microsoft endpoints with tokens taken from your own sign-in** (the same way the
Teams web client does, through a browser that is signed in). Use it with an account and a tenant where that is
allowed.

## What is in the image

`FROM scratch`, under `/opt/malrunar/rusty-teams/` (plus one supervisord fragment):

| Path | What |
|---|---|
| `web/` | The browser bundle: `index.html`, `web_app.js`, `web_app_bg.wasm` (about 34 MB) with `.br` and `.gz` copies, `NotoColorEmoji.ttf`. Static files: serve them from any web server, with the pre-compressed copies if it supports that |
| `bin/web-backend` | The native backend (release build, with the call engine and the prebuilt WebRTC library linked in) |
| `bin/start` | The launcher of the backend: reads only `MALRUNAR_RUSTY_TEAMS_*` settings (below) |
| `bin/sign-in` | The one-time sign-in: the backend's `--sign-in` in a visible window |
| `lib/common.sh` | Helpers of the two scripts |
| `/etc/supervisor/conf.d/malrunar-rusty-teams.conf` | One `[program:rusty-teams]` that runs `bin/start`, as the other components with a long-lived program do |
| `LICENSE`, `licenses/`, `THIRD-PARTY.txt`, `SOURCE.txt` | This repository's licence; upstream's, the WebRTC library's and the licence files of every Rust package built in; the list of those packages; the pinned sources and tool versions |

How it fits together: the page (`web/`) is the whole Teams UI. It never talks to Microsoft. It sends its
requests, script runs, a real-time event stream and its call commands to the backend's `/bridge/*` routes on
loopback, behind a shared secret, and the backend carries them out in the managed browser's signed-in Teams
tab (HTTP through the page's own tokens) and in its own call engine. You put a reverse proxy in front that
serves `web/` and forwards `/bridge/` to the backend with the `x-bridge-token` header added.

## Dependencies

Every component is opt-in; this one declares what it needs and checks it. `bin/start` and `bin/sign-in` exit
with status 78 (configuration error) and a message that names what is missing. The smoke test runs them once
without `desktop-base`.

| Needs | Why |
|---|---|
| [`desktop-base`](../desktop-base/) | Firefox (`/opt/malrunar/firefox/firefox`) as the managed browser, the shared libraries `web-backend` links (the smoke test checks with `ldd` that none is missing), `setpriv`, and, for the sign-in, a desktop session with a display |
| a user | Created in your own layer. The browser profile holds the Teams sign-in and belongs to one user: `bin/start` and `bin/sign-in` must run as the same one (`MALRUNAR_RUSTY_TEAMS_USER` when they start as root) |
| a display, for the sign-in only | `DISPLAY` (or `WAYLAND_DISPLAY`) of a running desktop session, for example the remote desktop of `desktop-base`. The running service is headless and needs none |
| a web server in front | Not part of the component: it serves `web/` and proxies `/bridge/` with the secret |

It does **not** need `node`, `work-browser`, `msteams-mcp` or any other component.

```dockerfile
FROM ghcr.io/iarnvidr/desktop-base:<tag>
COPY --link --from=ghcr.io/iarnvidr/rusty-teams:<tag> / /
```

## Settings

All optional unless marked; every one is an environment variable that `bin/start` / `bin/sign-in` read (and
nothing else: no user, path, secret or host name is built in).

| Variable | Default | Meaning |
|---|---|---|
| `MALRUNAR_RUSTY_TEAMS_DATA_DIR` | **required** | Directory with the managed browser's state and signed-in profile. Created if missing. Keep it on a persistent volume |
| `MALRUNAR_RUSTY_TEAMS_TOKEN` | **required** (`start`) | The shared secret, at least 24 characters. Every `/bridge/*` request must carry it in the `x-bridge-token` header. Passed to the backend through its environment, not its arguments, and removed from the environment before the browser starts |
| `MALRUNAR_RUSTY_TEAMS_USER` | | The user to run as when the script starts as root (the usual case under supervisord); required then. `MALRUNAR_RUSTY_TEAMS_ALLOW_ROOT=1` runs as root on purpose |
| `MALRUNAR_RUSTY_TEAMS_LISTEN` | `127.0.0.1:7721` | Address of the backend. The backend refuses anything but a loopback address |
| `MALRUNAR_RUSTY_TEAMS_BROWSER` | `/opt/malrunar/firefox/firefox` | The browser executable (Firefox or Chromium family) |
| `MALRUNAR_RUSTY_TEAMS_PROFILE_DIR` | `<data dir>/rusty-teams-<engine>` | Use exactly this profile folder |
| `MALRUNAR_RUSTY_TEAMS_DEBUG_PORT` | `9333` (Firefox) | Loopback port of the managed browser's remote protocol (1024 or higher) |
| `MALRUNAR_RUSTY_TEAMS_CALLS` | `1` | `0` starts the backend without the call engine (the call routes then answer that calls are switched off) |
| `MALRUNAR_RUSTY_TEAMS_RING` | `0` | `1` registers the call engine for incoming calls |
| `MALRUNAR_RUSTY_TEAMS_ENABLED` | `1` | `0` makes `bin/start` exit successfully without doing anything (an image that does not want the program) |
| `MALRUNAR_RUSTY_TEAMS_SIGN_IN_TIMEOUT` | `900` | Seconds `bin/sign-in` waits for the sign-in to finish |

### First start: sign in once

```sh
# in the desktop session (has a display), as the user that will run the service
MALRUNAR_RUSTY_TEAMS_DATA_DIR=/var/lib/rusty-teams /opt/malrunar/rusty-teams/bin/sign-in
```

It opens a visible window of the managed browser on the Teams sign-in, waits until the Teams page is signed
in (the backend exits with status 0 and says so), and leaves the profile in the data directory. Until then,
`bin/start` exits with status 3 and the message "no browser profile ... sign in once with `--sign-in`".
Afterwards `bin/start` runs the same profile headless; if Teams asks to sign in again later, the backend logs
that and the sign-in has to be repeated.

## Endpoints (all on the backend's loopback address, all behind `x-bridge-token`)

| Route | What |
|---|---|
| `GET /bridge/health` | `{"ok":bool,"protocol":1,"session":"ready" \| "sign-in needed" \| "no Teams tab open" \| "browser unreachable: ..."}` |
| `POST /bridge/request` | One request through the signed-in Teams tab |
| `POST /bridge/script` | Run one of the allow-listed scripts in a Teams tab (the allow-list is in the code, not a client choice) |
| real-time event stream | The Teams real-time events, for the page |
| call routes | Call commands in, call updates out (server-sent events): the page's `RemoteEngine` talks to the native call engine |

A request without the secret, or with a wrong one, gets `401` before anything is parsed. The backend serves
loopback only; the reverse proxy in front adds the secret and is the only thing that should be reachable.

Exit statuses of `web-backend`: 2 bad command line or no/short secret, 3 no browser, no profile or no session
on the browser, 4 sign-in failed or timed out, 1 anything else at run time. `bin/start` and `bin/sign-in` exit
78 for a setting or dependency that is missing.

## What is not implemented yet, and what was not verified

From the port's own notes (`docs/wasm-call-seam.md` of the patched tree, written while the call part was
being split off, so read it as the open list, not as a guarantee):

- **No real tenant, no real call.** The port has run against fakes only: the backend's tests use a fake
  call engine and fake browser transports, the page was exercised against a fake bridge. Sign-in, the
  real-time stream, search, chat and calls have not been tried against Microsoft. Expect things to break.
- **Remote video is not rendered in the page.** The backend announces a stream id per remote video and
  decodes the frames, but nothing in the page turns them into a picture yet (the frames are dropped by
  default). Audio, camera and screen-share media are handled by the backend's own engine and devices, not by
  the browser: device menus list the server's devices, and a background image names a path on the server.
- **The server-sent event stream does not replay**: a client that falls behind skips updates, and a client that
  connects after a call ended does not see its end.
- **Security model:** the shared secret plus loopback is the whole authentication; the page and the proxy are
  trusted. There is no per-user separation: one backend serves one Teams account.
- **Single account, single tenant per backend**, Linux x86-64 only (the prebuilt WebRTC library is
  `linux-x64`). No Windows, macOS or arm64 build.
- **The browser bundle is large** (about 34 MB of WebAssembly before compression, about 7 MB brotli): the first
  load of the page is slow.
- `docs/web-backend.md`, which upstream's port commit message mentions, is not part of the patched tree.

## How it is built

`Dockerfile`, with every input pinned in `pins.env`:

- upstream is fetched by commit id and asserted; the patches of `patches/` (`git diff --binary` of the port
  against that commit, split into four files by area: manifests and docs, the libraries that gain a
  WebAssembly build, the browser app and shell, the backend) are applied in file name order with `git apply`,
  and the resulting git tree must equal `RUSTY_TEAMS_PORT_TREE`, so a patch that no longer applies or changes
  the result fails the build;
- Rust, the WebAssembly standard library and `wasm-bindgen` are the official release downloads, checked by
  sha256 (the `wasm-bindgen` version must equal the one in `Cargo.lock`); the prebuilt WebRTC library that
  upstream's build script would download without a checksum is downloaded here, checked by sha256, and the
  build script is pointed at it (`LK_CUSTOM_WEBRTC`);
- the crates come from `Cargo.lock` (`--locked`), fetched in one step; the two builds then run with no network;
- the browser bundle is built first with upstream's own `crates/web-app/build.sh` (the `release-wasm`
  profile), its build directory is deleted, and only then is the backend built (`cargo build --release -p
  web-backend`), so two full target directories are never on the disk at once. The backend build takes about
  half an hour.

To change the port, regenerate the patches against the pinned commit, update `RUSTY_TEAMS_PORT_TREE` (the
build prints the tree it got) and bump `VERSION`.

## Tests

`test/smoke.sh <image-ref>` (run by `scripts/smoke.sh rusty-teams`; it needs a `desktop-base` image):
the file list and sizes, the licences, the supervisord fragment, `ldd` on the backend inside `desktop-base`,
`web-backend --help`, every missing setting reported by name with status 78, the loopback-only listen
address, a start without a profile failing cleanly (as the user and as root with `MALRUNAR_RUSTY_TEAMS_USER`),
and `test/e2e/health.sh`: the backend attached to a fake DevTools endpoint answers `/bridge/health` with the
secret and `401` without it. It signs in to nothing and starts no real Teams session.
