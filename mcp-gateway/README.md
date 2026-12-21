# mcp-gateway

A gateway that serves **stdio MCP servers** (the kind an agent starts as a child process) as **Streamable-HTTP MCP endpoints**
for remote clients: Claude Code, claude.ai and Claude Desktop connectors, Codex, ChatGPT and anything else that speaks the
MCP Streamable HTTP transport. Each client holds one thing, an **API key** (headless clients) or an **OIDC access token** from
your own identity provider (clients that only offer OAuth). The credentials of the servers themselves (signed-in browsers,
mail profiles, cloud logins) stay where the children run.

`mcp-gateway` is a **component image**: `FROM scratch`, with only `/opt/malrunar/mcp-gateway` and one supervisord fragment in it. It
contains no MCP server, no tool policy, no user name and no host name: you supply the **catalog** (which stdio command is served
under which name), one **policy file** per MCP (which tools exist and what each one is) and the settings below.

```dockerfile
COPY --link --from=ghcr.io/iarnvidr/mcp-gateway:<tag> / /
```

## Dependencies

Declared, and checked by the smoke test (the test image holds exactly these and nothing else):

* `python3` 3.11 or newer and the Python module `aiohttp`, from the image the component is copied into;
* `cryptography` (Python), only when OAuth access tokens are verified (`MALRUNAR_MCP_GATEWAY_OIDC_ISSUER`);
* `util-linux` (`setpriv`) when the start script runs as root and drops to `MALRUNAR_MCP_GATEWAY_USER`;
* the stdio MCP servers you list in the catalog: they are not part of this component.

If a dependency is missing the start script exits with status **78** and a message that names it (supervisord, using
`exitcodes=0`, then shows the cause instead of restarting forever).

## What is in the image

| Path | |
|---|---|
| `/opt/malrunar/mcp-gateway/*.py` | the gateway (`gateway.py`) and its modules; `admin.py` (key administration), `nginx_routes.py` (reverse-proxy routes), `conformance.py` (a runner of the standard's checks against an endpoint) |
| `/opt/malrunar/mcp-gateway/bin/malrunar-mcp-gateway` | what supervisord runs: checks the settings, creates the two private directories, drops root, starts the gateway |
| `/opt/malrunar/mcp-gateway/bin/malrunar-mcp-gateway-admin` | `admin.py` as the gateway's user |
| `/opt/malrunar/mcp-gateway/examples/` | a catalog and two policy files, as a starting point (they are tested, but name no real server) |
| `/etc/supervisor/conf.d/malrunar-mcp-gateway.conf` | the supervisord program `mcp-gateway`; delete the file in your own layer, or set `MALRUNAR_MCP_GATEWAY_ENABLED=0`, to not run it |

## Quick start

```sh
export MALRUNAR_MCP_GATEWAY_STATE_DIR=/var/lib/mcp-gateway          # audit log
export MALRUNAR_MCP_GATEWAY_SECRETS_DIR=/var/lib/mcp-gateway-secrets # keys; 0700, owned by the gateway's user
export MALRUNAR_MCP_GATEWAY_CATALOG=/etc/mcp-gateway/catalog.json
export MALRUNAR_MCP_GATEWAY_USER=mcp                                  # when started as root
/opt/malrunar/mcp-gateway/bin/malrunar-mcp-gateway-admin create --label "laptop" --scope notes
```

The gateway listens on `127.0.0.1:18800` (`MALRUNAR_MCP_GATEWAY_HOST`, `..._PORT`) and serves `POST /mcp/<name>`, `GET` and `DELETE`
for sessions, `GET /health` (loopback only) and, with OAuth on, the metadata routes below. It speaks plain HTTP: put TLS and a
public address in front of it. `nginx_routes.py` prints the `location` blocks for nginx, generated from the key prefix:

```sh
python3 /opt/malrunar/mcp-gateway/nginx_routes.py --upstream 127.0.0.1:18800 > mcp-gateway.locations.conf
```

## Settings

Every setting is an environment variable `MALRUNAR_MCP_GATEWAY_<NAME>`; nothing is built in. A required setting that is missing, or
an invalid value, ends the process with **status 78** and a message that names the variable. The old-to-new mapping for deployments
that already ran this gateway under other names is in the section [Moving a deployment](#moving-a-deployment).

### Required

| Setting | |
|---|---|
| `MALRUNAR_MCP_GATEWAY_STATE_DIR` | directory of the audit log (`audit.jsonl`, rotated at 20 MB, 3 kept) |
| `MALRUNAR_MCP_GATEWAY_SECRETS_DIR` | directory of `keys.json`, the OAuth deny list and the relay key; `0700`, owned by the gateway's user (the start script creates it) |
| `MALRUNAR_MCP_GATEWAY_CATALOG` | the catalog file (JSON, below); a catalog with no MCP is an error |

### Process

| Setting | Default | |
|---|---|---|
| `MALRUNAR_MCP_GATEWAY_USER` | none | the user the gateway and its children run as; **required when the start script runs as root** (children must not run as root). Never defaulted: there is no built-in user |
| `MALRUNAR_MCP_GATEWAY_ENABLED` | `1` | `0` makes the start script exit with status 0 |
| `MALRUNAR_MCP_GATEWAY_PYTHON` | `python3` | the interpreter |
| `MALRUNAR_MCP_GATEWAY_HOST`, `..._PORT` | `127.0.0.1`, `18800` | listen address |
| `MALRUNAR_MCP_GATEWAY_INSTANCE` | `default` | a name shown in `/health` and the start event of the audit log |
| `MALRUNAR_MCP_GATEWAY_MCPS` | all in the catalog | comma-separated subset of the catalog to serve |
| `MALRUNAR_MCP_GATEWAY_CHILD_ENV` | `{}` | a JSON object of strings: defaults added to the environment of every child (for example `{"HOME": "/home/mcp", "DISPLAY": ":1"}`). The gateway's own environment wins, then the catalog entry's `env` is applied on top; `MALRUNAR_MCP_GATEWAY_*` variables are never passed on. No login, home, display or user id is injected unless you set it here |
| `MALRUNAR_MCP_GATEWAY_PROTECTED_PID_FILES` | none | comma-separated pid files; a process group that contains one of those pids is never killed as a group when a session ends (a child that shares its group with a long-lived program) |

### Names and wire formats

These default to generic values. A deployment that already issued keys or OAuth scopes under other names sets them to the old
values and nothing it issued stops working (see [Moving a deployment](#moving-a-deployment)).

| Setting | Default | |
|---|---|---|
| `MALRUNAR_MCP_GATEWAY_KEY_PREFIX` | `mcpgw_` | API keys are `<prefix><16 hex>.<43 base64url>`; lower case letters, digits and underscores, at most 16, ending in `_` |
| `MALRUNAR_MCP_GATEWAY_SCOPE_PREFIX` | `mcp:` | OAuth scopes are `<prefix><mcp name>`, `<prefix>*` and `<prefix>write`; ends in `:` |
| `MALRUNAR_MCP_GATEWAY_ONE_SHOT_HEADER` | `X-MCP-One-Shot` | the request header that asks for a one-shot call |
| `MALRUNAR_MCP_GATEWAY_REALM` | `mcp-gateway` | the realm of `WWW-Authenticate` |
| `MALRUNAR_MCP_GATEWAY_RESOURCE_NAME` | `MCP {mcp}` | `resource_name` of the protected-resource metadata; `{mcp}` is the MCP name |
| `MALRUNAR_MCP_GATEWAY_WIDGET_URI_PREFIX` | `ui://mcp-gateway` | the prefix of the `ui://` widget resources (`<prefix>/screenshot`, `<prefix>/records`) |
| `MALRUNAR_MCP_GATEWAY_INSTRUCTIONS` | `{description}.` | the `instructions` sent for an MCP whose server sent none; `{description}` is the catalog description (at most 480 characters) |
| `MALRUNAR_MCP_GATEWAY_OIDC_CLIENT_CHATGPT`, `..._OIDC_CLIENT_CLAUDE` | `mcp-chatgpt`, `mcp-claude` | the OAuth client ids, registered at your identity provider, that the registration facade maps the two hosted connectors to |
| `MALRUNAR_MCP_GATEWAY_POLICY_DIR` | none | `<dir>/<mcp name>.json` is the policy of every MCP whose catalog entry has no `policy` path |

### Limits and behaviour

| Setting | Default | |
|---|---|---|
| `MALRUNAR_MCP_GATEWAY_MAX_BODY`, `..._MAX_MESSAGE` | 16 MiB, 64 MiB | request body; one line from a child |
| `MALRUNAR_MCP_GATEWAY_IDLE_TIMEOUT` | `240` | seconds of inactivity after which a session ends; `MALRUNAR_MCP_GATEWAY_IDLE_TIMEOUT_<NAME>` overrides it for one MCP (name upper-cased, `-` becomes `_`) |
| `MALRUNAR_MCP_GATEWAY_HANDSHAKE_TIMEOUT` | `60` | a session that gets no request after `initialize` ends after this (0 = off) |
| `MALRUNAR_MCP_GATEWAY_MAX_SESSION_AGE` | `43200` | every session ends after this many seconds |
| `MALRUNAR_MCP_GATEWAY_MAX_SESSIONS_PER_KEY`, `..._MAX_INFLIGHT_PER_SESSION`, `..._MAX_INFLIGHT_PER_KEY` | `6`, `8`, `16` | concurrency per key and per session (per MCP: `max_sessions` in the catalog) |
| `MALRUNAR_MCP_GATEWAY_KEY_RATE_PER_MIN`, `..._KEY_BURST` | `300`, `60` | requests per key |
| `MALRUNAR_MCP_GATEWAY_IP_RATE_PER_MIN`, `..._IP_BURST` | `600`, `120` | requests per client address |
| `MALRUNAR_MCP_GATEWAY_FAIL_RATE_PER_MIN`, `..._FAIL_BURST` | `10`, `10` | failed authentications per client address |
| `MALRUNAR_MCP_GATEWAY_GLOBAL_FAIL_RATE_PER_MIN`, `..._GLOBAL_FAIL_BURST` | `120`, `120` | failed authentications in total |
| `MALRUNAR_MCP_GATEWAY_SSE_AFTER`, `..._PING_INTERVAL` | `10`, `20` | a request still open after this many seconds is answered as an SSE stream; keep-alive comment interval |
| `MALRUNAR_MCP_GATEWAY_STOP_GRACE`, `..._REAP_INTERVAL` | `3`, `2` | seconds to wait for a child to exit before it is killed; how often idle sessions are looked for |
| `MALRUNAR_MCP_GATEWAY_ALLOWED_ORIGINS` | none | comma-separated `Origin` values that are accepted; a request with any other `Origin` is refused (browsers are not MCP clients here) |
| `MALRUNAR_MCP_GATEWAY_AUDIT_STDERR` | `1` | `0` writes the audit lines to the file only |
| `MALRUNAR_MCP_GATEWAY_ENRICH`, `..._WIDGETS` | `1`, `1` | `0` turns off the additions to what the child sends (annotations, titles, `structuredContent`, image text companion, version negotiation) / the `ui://` widgets. The tool policy is enforced either way |
| `MALRUNAR_MCP_GATEWAY_ONE_SHOT` | `1` | `0` refuses one-shot requests |
| `MALRUNAR_MCP_GATEWAY_STATELESS`, `..._STATELESS_MCPS`, `..._LIST_CACHE_SECONDS` | `0`, all, `300` | the stateless front for MCP `2026-07-28` (below) |

### OAuth (all off unless an issuer is set)

| Setting | Default | |
|---|---|---|
| `MALRUNAR_MCP_GATEWAY_OIDC_ISSUER` | none | the OpenID Connect issuer whose access tokens are accepted (`https` only) |
| `MALRUNAR_MCP_GATEWAY_OIDC_BASE_URL` | none | the public `https` origin of the endpoints (no path), the audience of a token is `<base>/mcp/<name>` |
| `MALRUNAR_MCP_GATEWAY_OIDC_OWNERS`, `..._OIDC_GROUPS` | none | the subjects or user names, and the groups, that may use the gateway; **at least one is required** |
| `MALRUNAR_MCP_GATEWAY_OIDC_CLIENTS` | any | restrict to these OAuth client ids |
| `MALRUNAR_MCP_GATEWAY_OIDC_WRITE` | `0` | `1` tells clients to request `<scope prefix>write` as well; otherwise tokens are read-only |
| `MALRUNAR_MCP_GATEWAY_OIDC_JWKS_URL`, `..._OIDC_USERINFO_URL` | `<issuer>/jwks.json`, `<issuer>/api/oidc/userinfo` | when the issuer uses other paths |
| `MALRUNAR_MCP_GATEWAY_OIDC_FACADE` | `0` | the registration facade and redirect relay (below) |
| `MALRUNAR_MCP_GATEWAY_OIDC_REDIRECTS` | none | extra allowed callbacks as `https-uri=client_id`, comma separated |
| `MALRUNAR_MCP_GATEWAY_REGISTER_RATE_PER_MIN`, `..._REGISTER_BURST`, `..._RELAY_RATE_PER_MIN`, `..._RELAY_BURST` | `10`, `5`, `60`, `30` | rate limits of the facade routes per client address |

## The catalog

The built-in catalog is empty. The catalog file is a JSON object of MCP name to entry (names are `[a-z0-9-]+`); an unknown key is an
error, and every error names the file. `examples/catalog.example.json` is a complete example.

| Key | |
|---|---|
| `argv` | the stdio command, a list of strings (required). One fresh child per MCP session, started as the gateway's user |
| `description` | one line, used for `instructions` |
| `policy` | path of this MCP's [policy file](#tool-policy); else `<POLICY_DIR>/<name>.json`. **Required in effect**: an MCP without a policy file is refused at startup, naming the MCP and the file |
| `max_sessions`, `tool_timeout`, `request_timeout`, `idle_timeout` | per-MCP limits (defaults 4 sessions, 300 s per tool call, 60 s per other request, the global idle timeout) |
| `env` | extra environment of the child (object of strings), applied after `CHILD_ENV` |
| `hint` | text appended to the error answered when the MCP is not ready or does not answer |
| `allow_path_token` | `true` lets `create --path-token` make keys for this MCP (see [Keys](#keys)); default `false` |
| `readiness` | a probe that runs before a session starts, so that a client gets a clear `503` instead of a hung child (below) |

**Readiness** is one of (`message` is what the client is told when the probe fails; `hint` is appended):

```json
{"type": "file", "path": "/run/example/ready", "message": "Not connected.",
 "notes": [{"if_exists": "/run/example/signed-out", "say": "The account is signed out."}]}
{"type": "http", "url": "http://127.0.0.1:9100/health", "timeout": 3, "message": "Not ready.", "unreachable": "Not answering.",
 "expect_list": {"key": "screens", "match": {"id": "main", "connected": true}}}
{"type": "tcp", "host": "127.0.0.1", "port": 9200, "timeout": 3, "message": "Not reachable."}
```

`file` is ready when the file exists; `http` when the status is below 400 and, if `expect_list` is given, the JSON array under `key`
has an element that equals every pair of `match`; `tcp` when the connection opens. Timeouts are at most 30 s.

## Tool policy

Every MCP has an explicit **tool policy file**. The gateway never guesses what a tool is from its name: a tool that is not listed does
not exist for any client, and the gateway refuses to start when an MCP has no valid file.

```json
{"schema": 1, "server": "notes", "scopes": {"read": "mcp:notes", "write": "mcp:write"},
 "tools": {"search_notes": {"class": "read", "scope": "mcp:notes", "idempotent": true, "open_world": false, "widget": "records"},
           "append_note": {"class": "write", "scope": "mcp:write", "confirm": false}}}
```

The file is strict: an unknown key, a bad class, a file for another MCP or a tool name outside `[A-Za-z0-9_.:/-]{1,96}` is an error.

| Key | |
|---|---|
| `class` | `read`, `write` or `destructive` |
| `scope` | recorded for humans; the gateway checks OAuth scopes against `SCOPE_PREFIX`, not against this string |
| `confirm` | recorded for clients and humans; **not enforced** (a confirmation step belongs to the tool) |
| `idempotent`, `open_world` | optional; become `idempotentHint` and `openWorldHint` |
| `widget` | optional: `screenshot` (the tool returns an image) or `records` (it returns a list of records) links the built-in `ui://` widget to the tool |
| `output_items` | optional: the tool's output is always a JSON array, so an `outputSchema` of `{"items": [...]}` is declared. Not guessed: only what the policy says |
| top level | `schema` (1), `server` (the MCP name), `scopes`, and optional `description`, `transport`, `note` |

Enforced for every key, in every path (session, one-shot request, batch), also with `ENRICH=0`:

* `tools/list` drops tools that are not listed (page by page); a read-only key also loses every tool whose class is not `read`.
* `tools/call` of an unlisted tool answers JSON-RPC `-32005` (audit reason `policy_unlisted`); a tool of another class for a read-only
  key answers `-32005` (`readonly_key`). A batch with any refused call runs nothing; the child is never reached.
* The annotations a client receives come from the policy and override what the child sends: `readOnlyHint` is `class == read`,
  `destructiveHint` is `class == destructive`.

Add a tool to the policy **before** the child offers it, with the least privileged class that is true (when unsure, `write`). There is
no key that may call unlisted tools.

## Keys

`malrunar-mcp-gateway-admin` (run it as the gateway's user, or as root with `MALRUNAR_MCP_GATEWAY_USER` set) reads the same settings:

```sh
malrunar-mcp-gateway-admin create --label "laptop" --scope notes,screens --expires 90d
malrunar-mcp-gateway-admin create --label "reader" --readonly
malrunar-mcp-gateway-admin create --label "connector" --scope notes --path-token --expires 30d
malrunar-mcp-gateway-admin list | revoke <key-id> | rotate <key-id> --grace 1h | mcps
malrunar-mcp-gateway-admin oauth-deny --client <client-id> | oauth-allow ... | oauth-list     # also --subject, --jti
```

* A key is `<prefix><id>.<secret>`: 16 hex characters of public id and 256 random bits. **The plaintext is printed once**; the key file
  holds only `HMAC-SHA256(per-key salt, secret)`. `keys.json` is `0600` in a `0700` directory; the gateway refuses a file that is readable
  by anyone else, owned by someone else or unparsable, and then denies everything.
* `--scope` lists the MCP names a key may use (default `all`); `--expires` sets an end date; `revoke` is live on the next request and closes that
  key's sessions within seconds; `rotate` keeps label, scope and flags.
* `--readonly` keys see and call only `read` tools. `--path-token` allows the key in the URL path (`/mcp/<name>/<key>`) for a client that
  cannot send a header; it implies `--readonly`, is only allowed for MCPs whose catalog entry has `allow_path_token`, and never for `all`.
  URLs get logged where headers do not: give such a key the narrowest scope and a short expiry, and keep access logging off for
  those routes (the generated nginx blocks do not log the path; the gateway itself never logs it).
* A header key is `Authorization: Bearer <key>` or `X-API-Key: <key>`; a query string is refused with `400` (no keys in URLs).

## What the gateway enforces

Authentication failures are all the same `401` and compared in constant time; per key, per address and global rate limits answer `429`
with `Retry-After` and a JSON-RPC `error.data.limit` (`ip_rate`, `key_rate`, `auth_failures`, `key_concurrency`, `session_concurrency`,
`mcp_sessions`, `key_sessions`, `not_ready`); full MCPs and keys answer `503`/`-32004`; request bodies above `MAX_BODY` answer `413`. Sessions
end after the idle, handshake and maximum age timeouts above; an unanswered request ends its session. The audit log records time,
client address, key id, MCP, HTTP and JSON-RPC method, tool name, status and outcome, and session open and close with the child's exit
status; it **never** records bodies, arguments, results, keys or session ids, and if it cannot be written the gateway answers `503`
rather than run unrecorded. The client address is taken from `CF-Connecting-IP` or `X-Forwarded-For` only when the peer is loopback.
It fails closed: no key file, wrong permissions, an expired or revoked key, an out-of-scope MCP or an audit failure start no child.

## What clients get on top of the stdio servers

The gateway only adds to what the child says. Switch items 2 to 4 off with `ENRICH=0` and item 6 with `WIDGETS=0`.

1. **Protocol version**: `initialize` is answered with the client's version when it is `2025-11-25`, `2025-06-18`, `2025-03-26` or `2024-11-05`,
   else `2025-11-25`; a later `MCP-Protocol-Version` outside the list is `400`. `server/discover` is `400` unless the stateless front is on.
2. **Annotations and titles** from the policy (see above).
3. **`structuredContent` and `outputSchema`**: a successful result whose only content is one text block holding a JSON object is also
   returned as `structuredContent` (an array as `{"items": [...]}`); `outputSchema` only for tools the policy marks `output_items`.
4. **Images** pass through; a result with an image and no text also gets a one-line text block.
5. **Progress and cancellation**: `notifications/progress` is forwarded on the request's SSE stream; `notifications/cancelled` reaches
   the child, and is sent for a request whose SSE stream the client dropped (noticed at the next keep-alive).
6. **`ui://` widgets** (MCP Apps): two small self-contained HTML pages, `<prefix>/screenshot` and `<prefix>/records`, linked from the tools whose
   policy entry has `widget`. They build the DOM with `textContent`, load nothing from the network and are not required to read a result.
   They have only been checked structurally, not inside a host.
7. **Slow calls**: a long tool call is answered as an SSE stream with a keep-alive, so a proxy's idle limit does not cut it.

**One-shot requests**: `POST /mcp/<name>` without `Mcp-Session-Id` but with the one-shot header (`X-MCP-One-Shot: 1` by default) starts
the child, does the handshake itself, forwards the request(s), answers and ends the child, so a script cannot leak a session. Limits and
policy apply as usual; `initialize`, `ping`, notifications and responses are refused.

**Stateless front** (`MALRUNAR_MCP_GATEWAY_STATELESS=1`, optionally limited by `..._STATELESS_MCPS`): requests of MCP `2026-07-28` are served without a
session (`server/discover` is answered locally, `tools/list` is cached for `LIST_CACHE_SECONDS` per MCP and read-only flag, every other
call runs in a short-lived child) with the same keys, scopes, policy, limits and audit. Off by default: a client that gets a working
`server/discover` does not fall back to sessions, so enable it for one MCP and one client first.

## OAuth access tokens

With `OIDC_ISSUER` set the gateway is an **OAuth 2.1 resource server** for your identity provider; it implements no authorization server.
It verifies RS256/ES256 JWTs (signature through the issuer's JWKS, `iss`, `exp`, `nbf`, `iat`, and `aud` equal to `<base>/mcp/<name>`), the
scope (`<prefix><name>` or `<prefix>*`; `<prefix>write` for write tools, otherwise the token is read-only), the owner (a subject, or a user
name or group looked up at the issuer's userinfo endpoint with a short cache), and the optional client list. A token for one MCP never
opens another. Without a token the `401` carries `WWW-Authenticate: Bearer realm="<realm>", resource_metadata=...`, and
`GET /.well-known/oauth-protected-resource/mcp/<name>` answers the RFC 9728 metadata (`404` unless OAuth is on). `oauth-deny` blocks a
subject, a client or one token id live.

Your identity provider needs an OpenID client per hosted connector with the redirect URIs the connector documents, the scopes above,
audience `<base>/mcp/<name>` for every MCP and `client_credentials` off. What the dialogs of each connector ask for changes; the vendors'
own pages are the authority.

**Registration facade and redirect relay** (`OIDC_FACADE=1`): hosted connectors register themselves dynamically (RFC 7591) and use a redirect
URI per connection, which an identity provider with static clients cannot allow. The facade answers `/.well-known/oauth-authorization-server`
and `/.well-known/openid-configuration`, `POST /oauth/register` (no state kept: it answers the registered client id for the connector's
redirect URIs, `OIDC_CLIENT_CHATGPT` and `OIDC_CLIENT_CLAUDE`, which must exist at the issuer) and relays `/oauth/authorize`, `/oauth/callback` and
`/oauth/token` to the issuer with a stateless, HMAC-signed state, so the connector needs only a login. `OIDC_REDIRECTS` adds callbacks.
Everything else (the login, the consent, the token) is your issuer's.

## Reverse proxy

`nginx_routes.py` prints the locations: the MCP route (`/mcp/<name>`, and `/mcp/<name>/<key>` generated from `KEY_PREFIX`, matching exactly
the shape of a key), a `404` for everything else under `/mcp/`, the protected-resource metadata, the two metadata documents and
`/oauth/(register|authorize|callback|token)`. Options: `--upstream host:port`, `--key-prefix`, `--auth-basic-off`, `--clear-header NAME`
(repeatable). Streaming needs `proxy_buffering off` and long read timeouts, which the generated blocks set.

## Moving a deployment

A deployment that already ran this gateway under other names keeps every key, OAuth scope and client id by setting:

* **`KEY_PREFIX`**, **`SCOPE_PREFIX`**, **`ONE_SHOT_HEADER`**, **`REALM`**, **`RESOURCE_NAME`**, **`WIDGET_URI_PREFIX`**, **`OIDC_CLIENT_CHATGPT`**,
  **`OIDC_CLIENT_CLAUDE`** and **`INSTRUCTIONS`** to the values it used before (a key file stays valid when the prefix is the one the keys were
  created under; a test in `test/test_compat.py` sets a non-default prefix, scope prefix and header and checks keys, scopes and the one-shot
  call);
* **`CHILD_ENV`** for the login, home and display variables the children need;
* **`allow_path_token`** in the catalog entries whose connectors use a key in the path;
* **`widget`** and **`output_items`** in the policy entries that used to be linked to a widget or an output schema by name rules;
* **`readiness`** in the catalog for what used to be a built-in probe, and **`PROTECTED_PID_FILES`** for a built-in protected process.

Every other setting kept the **same name after the `MALRUNAR_MCP_GATEWAY_` prefix** as before, with the same meaning and default. Settings
that no longer exist: the master switch that turned the tool policy off (there is none: an MCP without a policy file is refused), the
built-in probes and their settings, and the built-in catalog.

Behaviour that differs from the gateway this component was made from, on purpose: widgets, output schemas and path-key permission are
**explicit** (policy `widget`, `output_items`, catalog `allow_path_token`) instead of derived from MCP and tool names; there is no name-verb
heuristic for tools; an `http` readiness probe needs a status below 400; a missing policy file is a startup error, not a warning.

## Tests

```sh
scripts/build.sh mcp-gateway --load && scripts/smoke.sh mcp-gateway
```

The smoke test checks the file list (only `/opt/malrunar/mcp-gateway` and the supervisord fragment), the exit status 78 and the message for every
missing setting and for a missing dependency, the fragment, the generated nginx routes, and then runs the unit tests (`test/`, stdlib
`unittest`, with a fake stdio MCP server; about 280 tests) as an unprivileged user in a throwaway image of the pinned Ubuntu release with
`python3`, `python3-aiohttp` and `python3-cryptography`. The conformance runner (`conformance.py`) is the same set of checks to run
against a live endpoint.

## Licence

Apache-2.0 ([LICENSE](LICENSE)). No third-party code is included; see [THIRD_PARTY.md](../THIRD_PARTY.md).
