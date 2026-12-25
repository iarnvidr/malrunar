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
| `web/` | The browser bundle: `index.html`, `web_app.js`, `web_app_bg.wasm` (about 34 MB) with `.br` and `.gz` copies (made from the final module), `NotoColorEmoji.ttf`. Static files: serve them from any web server, with the pre-compressed copies if it supports that. `index.html` names the other two files with a content hash (`web_app.js?v=<hash>`, `web_app_bg.wasm?v=<hash>`), so a stale cached file cannot be mixed with a new page: serve `index.html` without long caching, the rest may be cached by URL |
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
| `MALRUNAR_RUSTY_TEAMS_CALLS` | `1` | `0` starts the backend without the call engine (the call routes then answer that calls are switched off). With `1`, calls still start only when an audio input or output is configured (below) |
| `MALRUNAR_RUSTY_TEAMS_AUDIO_INPUT` | | The server's microphone for calls, by device id or name as the audio server (PulseAudio or PipeWire) lists it, matched case-insensitively |
| `MALRUNAR_RUSTY_TEAMS_AUDIO_OUTPUT` | | The server's speaker for calls, likewise |
| `MALRUNAR_RUSTY_TEAMS_CAMERA` | | The server's camera by name, or `off`: calls then carry no camera. Unset: no camera is pinned. Used only when calls are on |
| `MALRUNAR_RUSTY_TEAMS_CALL_GUARD_URL` | | Loopback `http://` URL that is asked before a call starts or is accepted; only `200 {"busy": false}` lets it run (for a program that knows whether something else holds the audio devices). The backend refuses a URL that is not on loopback |
| `MALRUNAR_RUSTY_TEAMS_CALL_GUARD_OPTIONAL` | `0` | `1` lets a call go on when the guard cannot be reached (a `busy` answer still refuses). Needs the guard URL |
| `MALRUNAR_RUSTY_TEAMS_RING` | `0` | `1` registers the call engine for incoming calls |
| `MALRUNAR_RUSTY_TEAMS_MIRROR` | `1` | `0` switches the mirror off: no cache, no snapshot, no history; the snapshot routes then answer 404 |
| `MALRUNAR_RUSTY_TEAMS_MIRROR_CHATS` | `15` | How many of the most recent chats the frequent mirror pass reads (1 to 200); every other conversation is kept by the history backfill |
| `MALRUNAR_RUSTY_TEAMS_MIRROR_HISTORY_DAYS` | `0` | How many days back the history backfill reads (0 is everything; at most 36500) |
| `MALRUNAR_RUSTY_TEAMS_MIRROR_HISTORY` | `1` | `0` switches the history backfill off (the frequent mirror pass and the snapshot stay) |
| `MALRUNAR_RUSTY_TEAMS_ENABLED` | `1` | `0` makes `bin/start` exit successfully without doing anything (an image that does not want the program) |
| `MALRUNAR_RUSTY_TEAMS_SIGN_IN_TIMEOUT` | `900` | Seconds `bin/sign-in` waits for the sign-in to finish |

**Calls are off unless an audio device is named.** The call engine runs on the server, so its microphone and
speaker are devices of the server's audio system, and the engine never falls back to the system default of a
side that is configured: a default source can be the loopback monitor of the speaker, and the call would record
itself. So without `MALRUNAR_RUSTY_TEAMS_AUDIO_INPUT` or `MALRUNAR_RUSTY_TEAMS_AUDIO_OUTPUT`, `bin/start` logs
`starting without calls` and starts the backend with `--no-calls` (the page still works: chats, channels, the
mirror). With a device named, the engine runs with pinned devices: a device that is missing at call time is
not replaced (a missing input gives a listen-only call, a missing output no playback), a source called
`...monitor` is used only when named exactly, and the camera is only the configured one. A camera or a guard
without a device changes nothing: calls stay off.
Invalid values (`1`/`0` settings, the numbers, a guard URL that is not `http://`, the optional flag without a URL) make
`bin/start` exit 78 and name the setting.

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
| `GET /bridge/health` | Works in every state: `{"ok":bool,"protocol":1,"session":"ready" \| "starting" \| "sign-in needed" \| "no Teams tab open" \| "browser unreachable: ...","signedIn":bool,"calls":bool,"mirrorSyncedAt":unix seconds \| null,"mirror":{...}}`. `mirror` (the history backfill's progress: conversations, complete, messages, oldest, backfillDone) is absent without a history; the last four fields are absent in older backends |
| `GET /bridge/snapshot/meta`, `GET /bridge/snapshot` | The mirror's snapshot (below): its description (`etag`, `schemaVersion`, `syncedAt`, `bytes`) and the brotli-compressed sqlite file itself, with `ETag` / `If-None-Match` (`304`). `404` before the first snapshot and whenever the mirror is off. Served without a session |
| `POST /bridge/request` | One request through the signed-in Teams tab; older pages of a chat whose history the backfill finished are answered from the kept copy, also while signed out |
| `POST /bridge/script` | Run one of the allow-listed scripts in a Teams tab (the allow-list is in the code, not a client choice) |
| real-time event stream | The Teams real-time events, for the page (server-sent events, at most 8 streams) |
| `POST /bridge/call/command`, `GET /bridge/call/events` | Call commands in, call updates out (server-sent events): the page's `RemoteEngine` talks to the native call engine |
| `GET /bridge/call/state` | `{"engine":bool,"calls":[...]}`: which calls exist (id, state, direction, start time), how their audio is wired (device names and ids, `listenOnly`) and which remote video streams they have. Served in every state; `{"engine":false,"calls":[]}` without a session or engine (`--no-calls`) |
| `GET /bridge/call/video/{stream}` | The latest picture of a remote video stream as a JPEG (at most 15 a second, 1280 px wide; `304`, `204` and `404` as described in `docs/web-backend.md`) |

A request without the secret, or with a wrong one, gets `401` before anything is parsed. The routes that need
a session (`request`, `script`, real-time, `call/command`, `call/events`, `call/video`) answer `503` until the
backend has one. The backend serves loopback only; the reverse proxy in front adds the secret and is the only
thing that should be reachable. Every flag, route and answer is documented in `docs/web-backend.md` of the
patched tree (the part of the port that is also in this image's `SOURCE.txt`).

Exit statuses of `web-backend`: 2 bad command line or no/short secret, 3 no browser, no profile or no session
on the browser, 4 sign-in failed or timed out, 1 anything else at run time. `bin/start` and `bin/sign-in` exit
78 for a setting or dependency that is missing or invalid.

## Data files

In `MALRUNAR_RUSTY_TEAMS_DATA_DIR` (keep it on a persistent volume, owned by the service user, mode 700):

| Path | What |
|---|---|
| `rusty-teams-<engine>/` | The managed browser's profile, with the Teams sign-in |
| `cache.sqlite3` | The mirror's cache: chat list, teams and channels, recent messages, the calendar. Same schema as the app's own database. No tokens in it |
| `history.sqlite3` | The history backfill: the chat service's answers for every conversation's whole history, read backwards a page at a time, plus the progress of each conversation. Separate from the cache so that copying the cache for the snapshot never reads it. It holds your messages: treat it like the profile |
| `snapshot/` | `home.sqlite3.br` (the body of `GET /bridge/snapshot`) and `meta.json` (its description), written atomically. Another server can serve both while the backend is not running, if it sends the `etag` of `meta.json` as the snapshot's `ETag`, in quotes: the page does not use a download whose `ETag` differs from the description, and a plain static file server makes up its own (`console-apps` sends the right one) |

The mirror is a read-only headless sync of the account the profile is signed in to. It reads the newest
messages of the `MIRROR_CHATS` most recent chats every few minutes and on every real-time push (it opens one
more real-time socket, registered inactive, so it never claims presence), and a slower low-priority walk reads
every other chat and channel back to the start (or `MIRROR_HISTORY_DAYS`). It backs off on throttling. The
page loads the snapshot instead of syncing from scratch, and still shows it (read-only) when the sign-in has
lapsed or the browser is gone.

The server's snapshot decides what the page starts from. On every load the page asks for `snapshot/meta`,
whatever the age of its saved copy. It keeps the saved copy when the `etag` is the one it was made from, or
when the server's `syncedAt` is older than that; otherwise it downloads the snapshot and merges it into the
saved database. The version is stored with the database in one IndexedDB transaction, and a download whose
`ETag` differs from the description is retried once and then left unused. When the backend does not answer,
the page starts from its saved copy.

## Calls in the page

The web platform has one window, so the pre-join screen, the call and its end screen are drawn in the page
in place of the chat view; cancelling or leaving returns to it. Native builds keep their separate windows.
This repository's tests do not cover calls in the page.

## What is not implemented yet, and what was not verified

From the port's own notes (`docs/wasm-call-seam.md` of the patched tree, written while the call part was
being split off, so read it as the open list, not as a guarantee):

- **No real tenant, no real call.** The port has run against fakes only: the backend's tests use a fake
  call engine and fake browser transports, the page was exercised against a fake bridge. Sign-in, the
  real-time stream, search, chat and calls have not been tried against Microsoft. Expect things to break.
- **Remote video is served as pictures, not streamed.** The backend announces a stream id per remote video
  and serves its latest frame as a JPEG on request (`/bridge/call/video/{stream}`); it was exercised against
  fakes only. Audio, camera and screen-share media are handled by the backend's own engine and devices, not by
  the browser: device menus list the server's devices (the UI's device choices are not passed on while devices
  are pinned), and a background image names a path on the server.
- **The mirror's real-tenant behaviour is unmeasured:** calendar window, throttling and the real size of a
  snapshot and of `history.sqlite3`. Only the home tenant is mirrored.
- **The server-sent event stream does not replay**: a client that falls behind skips updates, and a client that
  connects after a call ended does not see its end.
- **Security model:** the shared secret plus loopback is the whole authentication; the page and the proxy are
  trusted. There is no per-user separation: one backend serves one Teams account.
- **Single account, single tenant per backend**, Linux x86-64 only (the prebuilt WebRTC library is
  `linux-x64`). No Windows, macOS or arm64 build.
- **The browser bundle is large** (about 34 MB of WebAssembly before compression, about 7 MB brotli): the first
  load of the page is slow.

## How it is built

`Dockerfile`, with every input pinned in `pins.env`:

- upstream is fetched by commit id and asserted; the patches of `patches/` (`git diff --binary` of the port
  against that commit, split by area into manifests and docs, the libraries that gain a WebAssembly build,
  the browser app and shell, and the backend, followed by smaller changes on top: calls in the single
  window, the server's snapshot version at start, the backoff of reloads for a missing token, a stop that keeps the key of the token cache, the push registration in the call state, the channels in each full mirror pass, a message that lets the embedding page open one chat, and the call token in the call state; the port's own `.github/` and build output are not
  part of them, and neither is `crates/web-app/dev/fixture.sqlite3`, a binary test database of the port's
  development scripts that no build step reads) are applied in file name order with `git apply`,
  and the resulting git tree must equal `RUSTY_TEAMS_PORT_TREE`, so a patch that no longer applies or changes
  the result fails the build;
- Rust, the WebAssembly standard library and `wasm-bindgen` are the official release downloads, checked by
  sha256 (the `wasm-bindgen` version must equal the one in `Cargo.lock`); the prebuilt WebRTC library that
  upstream's build script would download without a checksum is downloaded here, checked by sha256, and the
  build script is pointed at it (`LK_CUSTOM_WEBRTC`);
- the crates come from `Cargo.lock` (`--locked`), fetched in one step; the two builds then run with no network;
- the browser bundle is built first with upstream's own `crates/web-app/build.sh` (the `release-wasm`
  profile; the step then asserts that the hash in `index.html` is that of the shipped module and glue and that the
  `.br` and `.gz` copies decompress to the shipped module), its build directory is deleted, and only then is the backend built (`cargo build --release -p
  web-backend`), so two full target directories are never on the disk at once. The backend build takes about
  half an hour.

To change the port, regenerate the patches against the pinned commit, update `RUSTY_TEAMS_PORT_TREE` (the
build prints the tree it got) and bump `VERSION`.

## Upgrading from `0.10.1-web.4`

- SIGTERM, which supervisors send, now stops the backend the way SIGINT did: it closes its browser first, and no
  longer waits for open event streams, which never end on their own.
- The expiry of the token cache key is renewed every minute instead of once per start, so the key of a relaunched
  browser or of a new sign-in survives the next stop too.

## Upgrading from `0.10.1-web.3`

- When a token cannot be had, the backend reloads Teams less and less often instead of on every retry: each
  missing token reloads at once the first time and then 4, 8, 16 and at most every 30 minutes, whatever the others
  do. One reload serves the tokens that go missing together. It keeps looking without reloading as often
  as before. Reading the token from the page (not after a 401) or a relaunch of the managed browser ends its
  backoff, and so does restarting the backend. Each such reload is one log line.

## Upgrading from `0.10.1-web.2`

- The page asks the backend for the snapshot version on every load (before: only when its saved copy was over
  seven days old). A copy saved by the older page is reconciled with one download on the first load.
- A meeting opens inside the page instead of a second window.

## Upgrading from `0.10.1-web.1`

- Calls now need an audio device: set `MALRUNAR_RUSTY_TEAMS_AUDIO_INPUT` and/or `_AUDIO_OUTPUT`. A deployment that relied on
  the default `CALLS=1` and the system default devices now starts without calls (and says so in its log).
- The data directory gains `cache.sqlite3`, `history.sqlite3` and `snapshot/` (the mirror is on by default and
  reads the signed-in account in the background; `MALRUNAR_RUSTY_TEAMS_MIRROR=0` keeps the old behaviour).
- The page is a new bundle with versioned URLs: a reverse proxy that cached `index.html` for long should stop doing so.

## Tests

The image build runs the unit tests of the patched `session` crate (`cargo test -p session --lib`) and those of the
backend for stopping, for keeping the key, for the call state and for the mirror (`cargo test -p web-backend --lib`, filtered), and
those of the push registration state in `chatsvc`.

`test/smoke.sh <image-ref>` (run by `scripts/smoke.sh rusty-teams`; it needs a `desktop-base` image):
the file list and sizes, the licences, the supervisord fragment, `ldd` on the backend inside `desktop-base`,
`web-backend --help` (it must list the call, guard and mirror flags), every missing or invalid setting reported by name with status 78 (the call, guard and mirror settings included),
the call and mirror settings arriving at the backend as flags (calls off with a message when no audio device is named), the loopback-only listen
address, a start without a profile failing cleanly (as the user and as root with `MALRUNAR_RUSTY_TEAMS_USER`),
and `test/e2e/health.sh`: the backend attached to a fake DevTools endpoint answers `/bridge/health` with the
secret and `401` without it, no snapshot (`404`) and a call state without an engine. It signs in to nothing and starts no real Teams session.
