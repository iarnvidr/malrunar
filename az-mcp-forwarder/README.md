# az-mcp-forwarder

A stdio MCP server that forwards `tools/list` and `tools/call` to a remote HTTPS MCP endpoint and signs every request with an
access token from the Azure CLI sign-in of the machine it runs on. For an MCP server that is hosted behind Microsoft Entra ID
(for instance an Azure Function App) and a client that can only start local stdio servers.

It is a forwarder and nothing else: it has no tool table of its own, results pass through as the endpoint sent them, and the
endpoint's own JSON-RPC errors are handed on. `initialize` and `ping` are answered locally.

## The image

`FROM scratch`, holding `/opt/malrunar/az-mcp-forwarder/` only: the static binary `bin/az-mcp-forwarder` with its licence
files. Copy it into your image:

```dockerfile
COPY --link --from=ghcr.io/iarnvidr/az-mcp-forwarder:<tag> / /
```

## Dependencies

The Azure CLI (`az`) on `PATH`, signed in (`AZURE_CONFIG_DIR` selects the sign-in), in the image and container the forwarder
runs in. The component contains neither. The `devops-service` image of this repository has the Azure CLI.

## Command

```
az-mcp-forwarder            # speak MCP on stdin/stdout
az-mcp-forwarder --check    # initialize + tools/list against the endpoint; prints one JSON line; calls no tool
```

## Settings

All variables start with `MALRUNAR_AZ_MCP_FORWARDER_`. An empty value counts as not set.

| Variable | Default | Meaning |
|---|---|---|
| `URL` | required | The remote MCP endpoint. Must be `https://`. Redirects are not followed: the token only goes to this address |
| `TENANT` | required | The Entra tenant the tokens are asked for (id or domain name) |
| `AUDIENCE` | required | The `--resource` of `az account get-access-token` for every request no rule below covers |
| `TOOL_AUDIENCES` | none | `prefix=audience` entries, separated by commas or blanks, for tools that need another token; the longest matching tool name prefix wins. Example: `storage_=https://storage.azure.com` |
| `SERVER_NAME` | `az-mcp-forwarder` | The name in `serverInfo` |
| `INSTRUCTIONS` | a neutral note | The server instructions a client is given. Say here what the tools do and which of them change data |
| `SIGNIN_HINT` | ``run `az login` where this server runs`` | What a `signed_out` failure tells the reader to do |
| `CHECK_TOOL` | none | `--check` fails unless the listing has this tool |
| `TIMEOUT_MS` | `60000` | Timeout of one request |
| `ALLOW_HTTP` | off | `1` accepts `http://`. For tests only: the token would travel in clear text |

Exit status: `0` done, `1` the check or the session failed, `2` a bad argument, `78` a missing or unusable setting (the
message names it).

## Failures

A tool call that the forwarder itself cannot complete returns a result with `isError` and `code: sentence`; a listing returns
a JSON-RPC error with the same text and `data.code`.

| Code | Meaning |
|---|---|
| `signed_out` | The Azure CLI has no usable sign-in |
| `az_unavailable` | `az` could not be run or gave no token |
| `upstream_unauthorized` | HTTP 401 or 403 without a JSON-RPC error |
| `upstream_unavailable` | No connection, timeout, or an HTTP error without a JSON-RPC body. A call that changes data may or may not have taken effect |
| `upstream_bad_response` | The answer is not JSON-RPC |
| `upstream_response_too_large` | The answer is larger than 32 MiB |

## Tokens and logs

A token is kept in memory, per audience, until five minutes before it expires. It is never written to disk or logged, and
what `az` prints is never passed on. The only log line is the method, the failure code and the HTTP status.

## The endpoint it expects

One JSON-RPC request per HTTP `POST`, answered with a single `data:` frame, plain JSON or an empty `202`. The forwarder keeps
no session: it sends no `initialize` before `tools/list` or `tools/call` and does not handle `Mcp-Session-Id`, so the
endpoint must be stateless in that sense. Server-initiated messages, resources and prompts are not forwarded.
