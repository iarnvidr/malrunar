# Design

The control path is: controlling application -> owner-only Unix HTTP -> native messaging -> Firefox add-on ->
visible Teams controls. The application that offers the buttons to a person owns that person's authentication and
CSRF protection; it must send the observed session id and revision with every action and must not expose the socket,
selectors or scripts to its users or to a model.

## Browser behavior

- **Open meeting:** validates an approved Teams meeting URL and opens it in a
  separate window in the same profile. `opened` means navigation, not joined.
- **Continue in browser:** explicitly chooses the recognized Teams web launcher
  option, when needed. This is not the actual **Join** action.
- **Join:** clicks the unique visible **Join now** control after observing prejoin.
  Lobby admission/connection must subsequently be observed; a click never reports
  a connected call by itself.
- **Incoming calls:** detects a visible incoming offer in an existing Teams tab.
  Explicit audio/video answer first moves that exact tab into a dedicated window,
  then rechecks its session/revision and clicks the corresponding explicit mode.
  Reject only clicks the observed offer's decline control. It never auto-answers.
- **Outgoing calls:** opens an existing, exact chat ID first. The user must then
  explicitly choose audio or video. Dialing is enabled only after the visible
  header/client route identifies the same chat. A `/l/chat/...` navigation intent
  alone is not sufficient. No recipient is guessed from a display name or email.
- **Controls:** microphone, camera and hang-up use unique visible buttons with
  known Teams IDs/English or Danish accessible labels. Toggle polarity must be
  explicit. Missing, duplicated or unfamiliar UI disables the action.

Receiving calls requires a signed-in, running Teams web tab, connectivity and
the account's ordinary Teams calling permissions. This is not a background call
service when Firefox/Teams is closed. Browser support, tenant policy, rollouts,
device permissions or unexpected Teams DOM changes can require the desktop.

## Private interface

`server.py` uses `aiohttp` and binds **only** the Unix socket `MALRUNAR_TEAMS_CALL_SOCKET`
(default in the [README](../README.md#settings)). The parent
directory must belong to the browser owner with mode `0700`; the socket is
created `0600`. An existing live socket, symlink or non-socket is not replaced.
No TCP listener is exposed, and requests with browser `Origin` headers are rejected.
[`teams-service`](../../teams-service/) can connect to this socket and expose an
owner-scoped call API.

- `GET /health`: broker liveness and `browserConnected`; a live service does not
  imply that the user is signed in or that a call is connected.
- `GET /state`: state described below; every response has `Cache-Control: no-store`.
- `POST /actions`: `{action, sessionId, revision, url?, chatId?}`.
- `POST /extension/exchange`: fixed private native-host route. Not proxied to
  users or the network.

Actions are `open-meeting`, `open-chat`, `continue-web`, `join`, `answer-audio`,
`answer-video`, `decline`, `call-audio`, `call-video`, `mute`, `unmute`,
`camera-on`, `camera-off`, `hang-up`, `focus`.

Every action requires the exact observed `sessionId` and integer `revision`.
`open-meeting` also requires `url`; `open-chat` and both `call-*` actions require
`chatId`. The broker allows one in-flight mutation, expires commands after eight
seconds, and waits for the browser acknowledgement. Commands are delivered once,
not retried/replayed automatically. Each observed session/revision is single-use
for non-focus actions, even after timeout or a failed acknowledgement. A new
observed state is required before another mutation; refreshing the same snapshot
does not permit another call. Timeout means the outcome is **unknown**; inspect
the desktop if the state does not advance. Browser/content re-observation
immediately before the click checks the session/revision again.

Success is `{ok:true, action, status:"opened"|"executed", state}`. A structured
failure is `{ok:false, code, error}`, with HTTP `400`, `409`, `503`, or `504`.

State includes:

```json
{
  "enabled": true,
  "available": true,
  "state": "incoming",
  "sessionId": "document-uuid:1",
  "revision": 3,
  "observedAt": 1794570000.1,
  "title": null,
  "caller": "Observed caller name",
  "context": {"chatId": null, "url": "https://teams.cloud.microsoft/v2/", "title": null},
  "muted": null,
  "cameraOn": null,
  "capabilities": {"answer-audio": true, "answer-video": true, "decline": true, "join": false},
  "capture": {"allowed": false, "windowTitleToken": null, "activeTeamsTab": false},
  "ambiguous": false,
  "sessions": [],
  "error": null
}
```

States are `idle`, `prejoin`, `incoming`, `ringing`, `connecting`, `connected`,
`ended`, `signed-out`, `unavailable`. `available` describes the bridge connection,
not capability: an available but unrecognized page can advertise only `focus`
and/or safe navigation. Multiple live call surfaces disable all mutation/capture
until resolved in the desktop. A heartbeat expires after five seconds; a stale
page snapshot cannot be renewed by a still-running extension background process.
Session IDs survive prejoin/incoming -> connecting/connected, but rotate for a
fresh offer/document/lifecycle. Revisions change on semantic state changes, not
heartbeat timestamps or the call-duration counter.

Allowed meeting hosts are exactly `teams.microsoft.com` and
`teams.cloud.microsoft`, HTTPS only, no credentials/non-default port/control
characters/backslashes. Paths are `/l/meetup-join/<id>[/<segment>]` or `/meet/<digits>`.
Chat IDs have the form `19:<bounded identifier>@thread.v2`, `@thread.tacv2`, or
`@unq.gbl.spaces`. Deep links follow Microsoft's documented
`https://teams.microsoft.com/l/chat/<chatId>/conversations` format. No API call is
needed to open that URL.

## Capture authorization

Only an extension-created **single-tab** window may get a `TEAMSCALL_<32hex>` title
prefix via Firefox `windows.update({titlePreface})`. A fresh eligible call state,
active approved Teams URL, unique session and non-minimized window are required.
Navigation, an additional tab, switching active tabs, closing or stale content
revokes capture permission. The extension composites visible decoded Teams
media elements onto a black background. The native host replaces a single
owner-private frame in the shared runtime directory. The frame is the file
`latest` in `MALRUNAR_TEAMS_CALL_VIDEO_DIR`: 32 bytes SHA-256 of the session id, then a JPEG.
A reader must check that the digest matches the active session, stop when frames are older than
it accepts, and capture only the marked window. Audio capture is the reader's own concern.

## Limits to show your users

- Incoming calls are seen only while a signed-in Teams web tab runs. There is no background push.
- Only observed, unambiguous controls are enabled; English and Danish labels are known. A Teams UI change, a lobby,
  another language or a popup can need the desktop.
- Outgoing calls operate an existing chat. This is not a phone dialer or a name resolver.
- An acknowledgement means a button was clicked, not that a call connected. Timed-out actions are never retried.
- Video, if you use it, is a capture of the rendered window, not the Teams media stream.
