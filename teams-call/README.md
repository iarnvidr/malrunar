# teams-call

Call buttons of the Teams **web** client that is already signed in, in a local Firefox, for another program on the same
host: open a meeting or chat, join, answer, decline, dial, mute, camera, hang up, and read the observed call state.

```
your application -> private Unix socket (HTTP) -> server.py <- native messaging <- Firefox add-on -> visible Teams controls
```

It operates the web UI. It uses no Graph calling, no app registration or secret, no second sign-in, no cookies or tokens
taken from the profile, no private Teams API and no meeting bot. Firefox stays the Teams media endpoint.
[`docs/design.md`](docs/design.md) has the protocol, the state model, capture authorization and limits.

## Relation to msteams-mcp and teams-service

[`msteams-mcp`](../msteams-mcp/) and [`teams-service`](../teams-service/) read and write chats and calendar over HTTPS
with the signed-in session's tokens. `teams-call` shares none of that and needs neither: it clicks what is on screen.
`teams-service` is one client of its socket: set `MALRUNAR_TEAMS_SERVICE_CALLS_SOCKET` to the same path as
`MALRUNAR_TEAMS_CALL_SOCKET` (and see its README for the owner setting). Chat ids (`19:...`) are the same in both.

## Dependencies

Declared here; the program exits with status 78 and names what is missing.

| Needs | Why |
|---|---|
| `python3` with `aiohttp`, `bash`, `setpriv` | the socket broker (`server.py`) and the native host |
| Firefox that accepts an **unsigned local add-on** | `teams-call.xpi` is not signed. Use a build that allows it (ESR, Developer Edition, Nightly, unbranded) with `xpinstall.signatures.required=false` set by your own autoconfig, or sign the add-on yourself as unlisted. The component changes no signature setting |
| a signed-in Teams web tab | normally in the browser of [`work-browser`](../work-browser/), as the same user |

## Compose

`COPY --link --from=ghcr.io/iarnvidr/teams-call:0.1.0 / /` adds `/opt/malrunar/teams-call` and the supervisord program
`teams-call`. Two files belong outside that prefix, so you install them in your own layer: the native-messaging manifest
`share/malrunar_teams_call.json` (into `/usr/lib/mozilla/native-messaging-hosts/`, and `/usr/lib64/...` if your Firefox
reads that) and the `ExtensionSettings` entry of `share/policies.json.example` (merge it into your Firefox policy).
[`share/Dockerfile.example`](share/Dockerfile.example) shows both.

The add-on id is `teams-call-bridge@malrunar.invalid`, the native host name `malrunar_teams_call`, and a capturable
call window has the title prefix `TEAMSCALL_<32 hex>`.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `MALRUNAR_TEAMS_CALL_SOCKET` | `$XDG_RUNTIME_DIR/teams-call.sock`, else `/tmp/malrunar-teams-call-<uid>/teams-call.sock` | The broker's socket (absolute). The broker and Firefox may see different `XDG_RUNTIME_DIR`s: set it for both |
| `MALRUNAR_TEAMS_CALL_BROWSER_BRIDGE` | unset (off) | `1` in **Firefox's** environment lets that browser connect. Set it only for the normal browser launcher: sign-in or recovery profiles that load the same policy must not take over the bridge |
| `MALRUNAR_TEAMS_CALL_VIDEO_DIR` | `<runtime dir as above>/teams-call-video` | Where the native host keeps the latest captured frame (Firefox's environment) |
| `MALRUNAR_TEAMS_CALL_ENABLED` | `1` | `0`: the broker program exits with status 0 |
| `MALRUNAR_TEAMS_CALL_USER` | `MALRUNAR_WORK_BROWSER_USER` | The user the broker switches to when started as root; the same user as Firefox. Missing then: exit 78 |
| `MALRUNAR_TEAMS_CALL_ALLOW_ROOT` | `0` | `1` keeps root |
| `MALRUNAR_TEAMS_CALL_PYTHON` | `python3` | The interpreter of the broker |

The socket's directory must belong to that user with mode `0700`; the socket is `0600`; nothing listens on TCP and
requests carrying a browser `Origin` header are refused. Whoever can open the socket controls your calls.

## Tests

`test/smoke.sh <image>` runs the Python and Node tests inside a throwaway image (Ubuntu, `python3-aiohttp`, the
[`node`](../node/) component and jsdom). The DOM tests use synthetic HTML, not a recording of Teams: passing them is
not proof of a real call. Before relying on it, verify sign-in, join, incoming answer and reject, outgoing calls, every
control and hang-up with a test account and agreed participants.
