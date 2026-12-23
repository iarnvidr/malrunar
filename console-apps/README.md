# console-apps

Generic console code as a `FROM scratch` component: the server side of two alternative front ends that a
host "console" (a Python aiohttp web application) can serve next to its own pages.

| Module | What it is |
|---|---|
| `flectar.py` | Flectar Mail inside the console: the `/flectar/` bundle, the `/jmap/*` and `/.well-known/jmap` routes, `/api/flectar/*` (settings, status), the guard, the page-config object |
| `flectar_jmap.py` | JMAP front for the console's own `/api/mail/*` routes (called over loopback) |
| `flectar_caldav.py` | CalDAV face over the console's `/api/calendar/*` routes |
| `flectar_mirror.py` | the server-side SQLite copy of the mailbox and calendar that Flectar reads (lists, message bodies, attachments on demand, full-text index), and the tasks that keep it current and correct |
| `flectar_files.py` | optional: reads message content and the calendar change signal from the mail client's own profile files (read-only), instead of fetching every body through the host |
| `cache_mcp.py` | a read-only MCP server (stdio or loopback HTTP) over the mail mirror and a Rusty Teams backend cache; no write tools |
| `rteams.py` | Rusty Teams inside the console: the `/rteams/` bundle, `/api/rteams/*`, the allow-listed reverse proxy `/rteams/bridge/*` to the backend (see the `rusty-teams` component), the call guard |
| `bundle_serve.py` | serving a hand-placed WebAssembly bundle: versions, validators, `.br`/`.gz` siblings |
| `console_apps_host.py` | the seam to the host: settings, the host's names, origin, two mail reads, the call state |
| `manifest.json` | every module with its sha256 and the host-interface version it needs |

The code is loaded by the host as flat files (`import flectar`, `import rteams`, ...). The image holds only
`/opt/malrunar/console-apps/` (the modules, `manifest.json`, `README.md`, `LICENSE`); a deployment takes the files from
the image by digest and mounts them into the host's code directory next to, or over, the host's own copies. Nothing
is rebuilt.

## Dependencies

- A host console: a Python 3 aiohttp application that provides the modules and calls listed under
  [Host interface](#host-interface). The component does not carry or need any other component; it holds no
  host code.
- Python 3.9 or later and `aiohttp` (which brings `yarl`), as the host already has them. The component's tests run in the
  bare pinned Ubuntu image with `python3` and `python3-aiohttp` from the root apt snapshot, and nothing else.
- For Rusty Teams, the backend of the [`rusty-teams`](../rusty-teams/) component (or any process that speaks the same
  `/bridge/*` routes) on loopback. Flectar Mail needs the host's mail routes and a Flectar bundle placed by hand.

## Host interface

Host interface version: 1 (`console_apps_host.INTERFACE_VERSION`; `manifest.json` names it per module). It is the
interface of the host console as released at the commit the component was made drop-in compatible with; a host
that offers more (see "Optional") is used when the offer is there.

### Python modules the host provides (flat imports, imported when the component's module is)

| Module | Name | Signature / type | Behaviour relied on |
|---|---|---|---|
| `users` | `DEFAULT_USER` | `str` | the owner: the only user who may use Flectar and Rusty Teams; the owner's files are directly in the state directory |
| `users` | `request_user(request)` | `-> str \| None` | the user a request belongs to, from the `Remote-User` header; `None` for a user the host does not know |
| `users` | `user_dir(state_dir, user)` | `-> pathlib.Path` | the state directory of a user (`state_dir` itself for the owner) |
| `pwa` | `STATE` | `web.AppKey` | `app[pwa.STATE].origin` (`str`, no trailing slash) is the console's canonical origin, when the host's pwa service is registered |
| `pwa` | `CSRF_VALUE` | `str` `"<tag>-pwa"` | only used (with `mail.CSRF_VALUE`) to learn `<tag>` |
| `mail` | `CLIENT` | `web.AppKey` | `app[mail.CLIENT]` is the mail client object (below) when mail is enabled; no mirror starts without it |
| `mail` | client `await call(tool, arguments, timeout=...)` | `-> list \| dict` | `listFolders` (`[]` of `name, path, type, accountId, totalMessages, unreadMessages, depth`), `listAccounts` (`[]` of `id, name, type, identities`), `getRecentMessages` (arguments `folderPath, daysBack, maxResults, offset, includeSubfolders, unreadOnly, flaggedOnly`; a `dict` of `messages, totalMatches, offset, limit, hasMore`, or a plain list) |
| `mail` | client `accounts` | `list`, assignable | the account list, filled on first use from `listAccounts` |
| `mail` | `MailError` | `Exception`, takes a message | raised by the client |
| `mail` | `signed_out()` | `-> str \| None` | when the sign-in lapsed (text), `None` while signed in |
| `mail` | `CSRF_VALUE` | `str` `"<tag>-mail"` | the `X-Requested-With` value the `/api/mail/*` routes want on writes; `<tag>` is the host's name for itself |
| `mail` | `ALL_TIME_DAYS` | `int`, optional | the `daysBack` that means "everything" (36500 when absent) |
| `teams` | `CSRF_VALUE` | `str` `"<tag>-teams"` | the `X-Requested-With` value the `/api/calendar/*` routes want |

`<tag>` is derived from these constants (`mail.CSRF_VALUE` without its last word, else `pwa`'s or `teams`'). The values of
the component's own `X-Requested-With` headers (`<tag>-flectar`, `<tag>-rteams`) are `<tag>` plus the module name. The
host's *stem*, the first word of `<tag>`, is what the released host code named three things after, and what the component
names them after too, so that a client's or a saved mirror's ids made by the host's own copy stay valid: the JMAP account id
(`<stem>`), the synthetic shared-account mailboxes (`<stem>account://...`) and the class of the plain-text wrapper that the
host's mail routes put in message documents (`<pre class="<stem>-text">`). The setting `ACCOUNT_STEM` overrides the stem.

Optional, used when present: `mail.folders_data(client)` and `mail.list_messages(client, folder, offset, limit, unread,
flagged)` (coroutines; the host's own, used directly instead of the component's version); for the call guard the modules
`teams_call` (`CLIENT`, an `AppKey`, and `get_state(app, owner)`, a coroutine answering a `dict` with `available` and `state`),
imported only when the guard is asked.

### What the host's `app.py` calls (and nothing else)

```python
flectar.enabled() -> bool                       flectar.register(app, state_dir, port)    # port: the console's own, for loopback calls
flectar.page_config(request) -> dict            # app's page config key "flectar"
rteams.enabled() -> bool                        rteams.register(app, state_dir)
rteams.page_config(request) -> dict             # app's page config key "rteams"
rteams.set_call_hooks(app, on_command=None, replay=None)    # optional, after rteams.register()
```

`set_call_hooks()` lets a host follow the calls made through the bridge, for example to raise its own alert for a
ringing call and stop it again. `on_command(body, answer)` (bytes) is called after the backend answered
`POST /rteams/bridge/call/command` with 200. `replay()` returns complete server-sent events (bytes) that are written
first to every new `/rteams/bridge/call/events` stream, so a page that opens late still sees a ring that is pending.
Both are plain functions that run on the event loop and must not block; one that raises is reported to the loop's
exception handler and changes nothing about the answer or the stream.

`register()` must run before the application starts (it adds middlewares, startup and cleanup hooks and routes).
`flectar.register()` is called only when the mail routes are registered. The signatures and return shapes are those of
the released host code. The page-config objects keep their keys (`available`, `mail`/`calendar` or `teams`) and add
`bundle` (`{"version": "<12 hex>"}` or `null`; the bundle's assets are at `/flectar/v/<version>/` and
`/rteams/v/<version>/`) and, for Flectar, `status` (`{"readOnly": bool, "reason": str|null}`). A front end that does not know
the new keys ignores them. The same status, with `since`, `mirror` and `bundle`, is at `GET /api/flectar/status`.

### HTTP the host serves, called by the bridge over loopback

With `Remote-User: <owner>` and (on writes) `X-Requested-With: <mail or calendar value>`:
`GET /api/mail/folders`, `GET /api/mail/messages?folder=&offset=&limit=`, `GET /api/mail/message?folder=&id=&remote=1`,
`GET /api/mail/search?q=&offset=&limit=&body=1`, `GET /api/mail/attachment?folder=&id=&part=&download=1`,
`POST /api/mail/drafts`, `POST /api/mail/send`, `POST /api/mail/messages/update`, `POST /api/mail/messages/delete`,
`GET /api/calendar/status`, `GET /api/calendar/events?start=&end=`, `POST /api/calendar/events`,
`POST /api/calendar/events/<id>/update`, `POST /api/calendar/events/<id>/delete`.

### Middleware order

The host's own authentication middleware runs before the component's guards (it is first in the application's list). It
must let a request with an owner `Remote-User` header through. `GET /api/rteams/call-guard` passes through the
component's guard without an owner check (it answers loopback requests only, see below), but not through a host
authentication middleware that wants a user: the backend must send the owner's `Remote-User` header with it.

## Re-implemented inside the component (so the host needs no change)

- `console_apps_host.folders_data(client)` and `list_messages(client, folder, offset, limit, unread, flagged)`: what the
  mirror's refresher reads, built on `client.call(...)` and `mail.signed_out()`, with the same answers as the host's
  `/api/mail/folders` and `/api/mail/messages` routes. A host that has functions of these names uses them.
- The Flectar status and bundle versions in the existing `flectar` and `rteams` page-config objects and at
  `/api/flectar/status`, in place of new keys in the host's `app.py`.
- `GET /api/rteams/call-guard`, the Rusty Teams offline answers and the new bridge routes (below).

## Settings

Every setting is `MALRUNAR_CONSOLE_APPS_<NAME>`. A host that already configures the modules through variables of its own
(a fixed prefix in front of the same `<NAME>`) keeps working: give the prefix in `MALRUNAR_CONSOLE_APPS_ENV_PREFIX`
(the empty string turns it off), or leave it unset and the prefix is found when exactly one prefix stands in front of
a known name among the environment variables (with several prefixes none is used and one line on stderr says so: set the variable explicitly). Both are read; `MALRUNAR_CONSOLE_APPS_<NAME>` wins.

| `<NAME>` | Default | Meaning |
|---|---|---|
| `FLECTAR` | off | `1` registers Flectar Mail (the host also needs its mail routes) |
| `FLECTAR_DIR` | `<state>/flectar-bundle` | folder with `index.html`, `flectar_browser.js`, `flectar_browser_bg.wasm`, `source.tar.gz` |
| `FLECTAR_MIRROR` | `1` | `0` turns the mailbox mirror off (live reads) |
| `FLECTAR_BODY_DAYS` | `180` | bodies are kept for messages newer than this; headers are kept for everything the mirror lists |
| `FLECTAR_BODY_BYTES` | `2147483648` | cap for stored bodies; the oldest are dropped first and are not fetched again |
| `FLECTAR_ATTACHMENT_BYTES` | `536870912` | cap for attachment bytes kept after a download (least recently used goes first) |
| `FLECTAR_BACKFILL` / `FLECTAR_BACKFILL_DELAY` | `1` / `0.5` | `0` turns the background body fill off; seconds between two body reads |
| `FLECTAR_BACKOFF_SECONDS` | `2` | first pause the load gate adds after a slow or failed host call (doubles up to 120 s) |
| `FLECTAR_STALE_SECONDS` | `1800` | a folder not synced for this long is reported stale |
| `FLECTAR_CALENDAR_PAST_DAYS` / `FLECTAR_CALENDAR_FUTURE_DAYS` | `365` / `730` | the calendar window that is mirrored |
| `FLECTAR_PROFILE_DIR` | none | the mail client's profile directory, mounted read-only; unset (or not a directory) keeps the polling path |
| `FLECTAR_FILE_WATCH` | `1` | `0` turns inotify off (a periodic rescan remains) |
| `RTEAMS` | off | `1` registers Rusty Teams |
| `RTEAMS_DIR` | `<state>/rteams-bundle` | folder with `index.html`, `web_app.js`, `web_app_bg.wasm`, `NotoColorEmoji.ttf` (each optionally with `.br`/`.gz`) |
| `RTEAMS_BACKEND_URL` | `http://127.0.0.1:18395` | the backend, on loopback |
| `RTEAMS_BACKEND_TOKEN` | none | sent as `X-Bridge-Token`; popped from the environment when `rteams` is imported; without it every bridge route answers 503 |
| `RTEAMS_SNAPSHOT_DIR` | `<state>/rteams-backend/data/snapshot` | where the backend keeps `meta.json` and `home.sqlite3.br` |
| `ACCOUNT_STEM` | first word of the host tag | see the host interface above |
| `PWA_ORIGIN` | none | the canonical origin when the host's pwa service holds none; with none anywhere, the scheme and host the request arrived on (`X-Forwarded-Proto` honoured) |

There is no default origin. `<state>` is the console's state directory as given to `register()`; with the state mounted at
`<root>`, a console state directory of `<root>/console` puts the backend's snapshot at
`<root>/console/rteams-backend/data/snapshot/`.

## The mirror and how it is kept trustworthy

The mirror is one SQLite file per owner (`<state>/users/<owner>/flectar/mirror.sqlite3`, WAL, mode 0600). It holds
folder lists, message rows, bodies, attachment bytes, a full-text index and the calendar window. Every read the Flectar
front end makes is answered from it; the host's mail client is asked only to fill and check it.

1. **Never authoritative.** The file is a disposable cache. Its `user_version` is checked at open, then `PRAGMA quick_check`;
   another version, a file from before versioning, or any corruption (also found while running: a `database disk image is
   malformed` error) deletes the file and starts a new one with a new epoch, so clients fetch their lists again. Nothing the
   user wrote lives only here: drafts, settings and everything else stay with the host. The first start after an upgrade of this
   component rebuilds the file once.
2. **Write-through.** After the host confirms a write the bridge made (read or star mark, move, delete, calendar create,
   change or delete) the row is changed in the mirror in the same request and the change is written to the journal, so the
   client's next `Email/changes` has it. A refused or failed write leaves the mirror untouched. The affected folders are also
   marked so the next passes read them from the host.
3. **Reconciliation.** Besides the cheap change check (below), one folder per pass is compared completely (ids, flags and
   membership against the host's list), the folder that was compared longest ago and only when it is due (an hour while no
   client listens, ten minutes while one does). A difference the counts had not shown is a correction: the row is fixed,
   the journal tells the clients, `corrections` in `/api/flectar/status` counts it (`removed`, `added`, `flags`, plus the last
   one with its folder) and one line is logged with its kind. A non-zero counter means the incremental path has a gap.
4. **Change detection.** The host's mail interface (`listFolders`, `getRecentMessages`, `getMessage`, `searchMessages`) has no
   change token, no modified-since and no push. The cheapest check is `listFolders`: it carries `totalMessages` and
   `unreadMessages` per folder. A pass is one such call; only a folder whose counts moved is listed. With nothing changing,
   the passes grow further apart (up to 180 s) and the steady state is about one `listFolders` call per 3 minutes plus one folder
   comparison per pass that is due (about one list read every few minutes, spread over the folders). A client listening to
   the push stream, a write through the bridge, or a file change (below) shortens that at once.
5. **Load.** The mirror's host calls go through one gate: one call at a time, never while a request from a client is being
   answered (interactive requests go first), and after a slow (over 5 s) or failed call a pause that doubles up to two
   minutes. A body that cannot be read (not downloaded, gone) is not retried for an hour, and the mirror's own backlog or
   failures never mark the account read-only: that follows only the host being unreachable for whole passes.
6. **Staleness is visible.** `/api/flectar/status` lists every folder with `syncedAt`, `stale` and its last error, and the
   total backlog (`backfill`: messages with and without a body, state `running`, `paused`, `capped` or `complete`). A list or
   query answered from a folder that has not been synced for `FLECTAR_STALE_SECONDS` carries `mirrorSyncedAt` and
   `mirrorStale: true`.

Bodies are filled in the background, newest first, at the rate `FLECTAR_BACKFILL_DELAY` allows; `Email/get` answers a body
from the mirror first and falls back to the host (and keeps the answer). Attachment bytes are fetched when first asked for
and kept, least recently used out first. The calendar window (a year back, two years ahead) is read in chunks of at most a
year, replaced as a whole when it succeeds and left as it was when it fails; an empty calendar list never wipes a copy.

## The cache MCP server

`cache_mcp.py` is a standalone, read-only [MCP](https://modelcontextprotocol.io) server: Python standard library plus the
pinned `aiohttp`, the JSON-RPC subset (initialize, ping, tools/list, tools/call) written by hand. It opens the files with
`mode=ro` and `PRAGMA query_only`, and offers no tool that writes anywhere.

```sh
python3 /opt/malrunar/console-apps/cache_mcp.py --http 127.0.0.1:PORT --mail-db /path/to/<owner>/flectar/mirror.sqlite3 \
    [--teams-db /path/to/rteams-backend/data/cache.sqlite3] [--token-file FILE] [--path /mcp] [--stale-seconds 1800]
python3 /opt/malrunar/console-apps/cache_mcp.py --stdio --mail-db ... [--teams-db ...]
```

The same options can be given as `MALRUNAR_CONSOLE_APPS_MCP_HTTP`, `_MAIL_DB`, `_TEAMS_DB`, `_TOKEN_FILE`, `_PATH` and
`_STALE_SECONDS`. There are no default paths: one process serves the cache files of one owner. The HTTP transport accepts
`POST <path>` only, from a loopback address with a loopback `Host` and (when present) a loopback `Origin`; a deployment
that exposes it routes to it through its own authenticating reverse proxy. A bearer token from `--token-file` is checked in
addition when given.

Tools: `mail_list_folders`, `mail_list_messages`, `mail_get_message`, `mail_search`, `calendar_list_events` (mail mirror);
`teams_list_chats`, `teams_get_messages`, `teams_search` (Rusty Teams backend `cache.sqlite3`). Every result carries
`syncedAt`, `ageSeconds` and `stale`. A missing file, a file that is not a database or has another schema gives a tool error
saying so. The Teams tools read the table layout of the Rusty Teams store (`chats`, `channels`, `teams`, `messages`,
`message_search`, `search_keys`) and use a plain match when its search index is absent.

## File ingest (optional)

With `FLECTAR_PROFILE_DIR` set to the mail client's profile directory (mount it read-only), `flectar_files.py` supplies
message content from the client's own files and a free change signal; unset, or when the folder is absent, nothing changes
and the polling path above is what runs.

- **What is read.** Maildir stores (one `.eml` per message under `cur/` and `new/`) and mbox stores (offsets kept, only the
  appended part is read; an in-place `X-Mozilla-Status` deleted flag drops the message; a smaller file, another inode or a changed
  start means compaction and the folder is read again from its start). The account directory is read from the client's `prefs.js` (`hostname`, `userName`, `directory-rel` of each `mail.server.*`), not guessed from the host name: a second account on the same host lives in `<host>-1`, and a folder URI is matched on host and user (a user the settings do not know is never mapped to another account's folder). Without a `prefs.js` a directory named like the host is used. Folder names are decoded (`.sbd` nesting, `%`-escapes,
  modified UTF-7) and matched to the host's folder ids; a folder whose disk name cannot be matched is matched by the message ids
  it holds, and an unmatched one is listed in the status and left to the polling path.
- **Identity.** A message's id is its `Message-ID` header without the angle brackets, which is what the host's mail interface
  uses as the row id; the folder is the host's folder URI. File key and host key are therefore the same pair and no join is
  needed. Duplicate ids in one folder are one id (the newest file wins, the rest are counted). A message without a
  `Message-ID` has an id the client invents, which a file cannot give: it is counted and its body comes from the host.
- **Division of labour.** Files give bodies, text, attachment metadata and attachment bytes (read from the file when
  downloaded). Membership, read/flag state and unread counts come from the host's cheap check, not from the client's `.msf`
  index files (a Mork parser would be a second, fragile reader for state the host already gives cheaply). A message that has
  HTML is shown with the host's sanitised document, fetched once on first open and then kept; this module does not produce
  HTML for a browser.
- **Speed and shape.** Measured on a real profile: about 50 files/s on a busy machine at low priority, all message files CRLF, the X-Mozilla-Status of maildir files constant (read bit only, so it is never used: flags come from the host), duplicates by Message-ID around 12 % of files and files without a Message-ID around 10 % (small synthetic text messages, concentrated in a few folders; their id is invented by the client from a hash this reader cannot reproduce, so their bodies come from the host). Large mbox folders are scanned through a memory map.
- **Change signal.** inotify (through `ctypes`, Linux only; `FLECTAR_FILE_WATCH=0` or another system uses a periodic rescan)
  marks the folder that changed so the host's list is read now; half-written files wait until the size and time are steady.
  The status (`files` in `/api/flectar/status`) counts, per folder, the messages the host lists that have a file and those that do not (`hostOnly`: not downloaded, or no `Message-ID`); membership itself stays with the host's list and its reconciliation.
- **Calendar.** The client's local calendar database (`calendar-data/*.sqlite`) is opened read-only (`mode=ro`, WAL tolerated,
  read from a copy when locked) only to check that its `cal_events` table has the columns this reader knows and to see
  that it changed. A change wakes one calendar sync; the events themselves still come from the host's calendar API, because
  recurring events are expanded there. An unknown schema, or a local calendar with no events (the calendar the host shows may live elsewhere, and an empty file never changes), is reported and the polling interval stays. Even when it is used, a sync runs at least hourly.

## Rusty Teams routes

The proxy answers only the routes of an allow-list; anything else is a 404. Besides the original ones
(`GET health`, `POST request`, `POST script`, the realtime and call command routes, `GET call/events`):

| Route | Behaviour |
|---|---|
| `GET snapshot/meta` | JSON, passed through; with the backend unreachable or answering 5xx, `meta.json` from the snapshot folder |
| `GET snapshot` | the backend's binary snapshot as it is (`Content-Encoding`, `ETag`, `Content-Type`, `Cache-Control` kept; `If-None-Match` and `Accept-Encoding` forwarded, a 304 passed on). With the backend unreachable or answering 5xx: `home.sqlite3.br` from the snapshot folder with `Content-Encoding: br`, an `ETag` (from `meta.json` `etag`, else made from its size and `meta.json`), `If-None-Match` honoured, `X-Snapshot-Source: disk`; only when `meta.json`'s `bytes` equals the body's length, else 503 |
| `GET call/state` | JSON, passed through |
| `GET call/video/<stream>` | one JPEG frame; `If-None-Match` forwarded, `ETag` kept; statuses 200, 204, 304 and 404 are the backend's, anything else is a 502/503 here. The stream id may be percent-encoded once and contains only letters, digits and `. _ : @ = + -` with `/` between non-empty segments (at most 200 characters); it is sent to the backend as one fully escaped path segment, so it cannot leave the route. Anything else is a 404 and never reaches the backend. No query is forwarded |
| `GET health` | with the backend unreachable or answering 5xx: status 200 with `{"ok":false,"protocol":1,"session":"backend down","signedIn":false,"calls":false,"mirrorSyncedAt":<...>}`; `mirrorSyncedAt` is the first of `mirrorSyncedAt`, `syncedAt`, `synced_at`, `updatedAt` in `meta.json` that is a string or number, else `null` |

`GET /api/rteams/call-guard` answers `{"busy": bool, "reason": "..."}` for the backend. `busy` is true when the host's call
state, as `teams_call.get_state(app, <owner>)` answers it with `available` true, is one of `prejoin`, `incoming`, `ringing`,
`connecting` or `connected` (`console_apps_host.BUSY_STATES`, the states in which the released host sees a call) for the owner. When the host has no call support, or its answer cannot be read, it is `{"busy": false}` with
the reason; that is a limitation of what the released host exposes, and the backend must treat "not busy" as "not known to be
busy". It answers only a request that arrived from a loopback address, with a loopback `Host`, and without
`Forwarded`, `X-Forwarded-*`, `X-Real-IP`, `Via` or similar headers; everything else gets a 403.

## Files for a deployment

Take `/opt/malrunar/console-apps/*.py` from the image and mount them into the host's code directory. The
host's own copies of `flectar.py`, `flectar_jmap.py`, `flectar_caldav.py` and `rteams.py` are replaced; `flectar_mirror.py`,
`flectar_files.py`, `bundle_serve.py` and `console_apps_host.py` are added. Mount all of them (they import each other by flat name).
`cache_mcp.py` imports none of them and runs as its own process (see below).
`manifest.json` lists them with their hashes.

## Test

`test/smoke.sh <image-ref>` (run by `scripts/smoke.sh console-apps`) checks the file list, builds a throwaway consumer
(pinned Ubuntu, `python3`, `python3-aiohttp`, the component) and runs the unit tests in it with the stand-in host modules
of `test/fakehost/` (written from the interface above; no host code). Locally, with `aiohttp` installed:
`python3 -m unittest discover -s console-apps/test`. `python3 console-apps/scripts/manifest.py` rewrites
`manifest.json` after a change (a test checks it).
