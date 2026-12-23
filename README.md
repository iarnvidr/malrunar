# malrunar

Container images for running a remote desktop with a browser, OBS and a Guacamole gateway, for
example a desktop you join video calls from and stream through OBS. The parts are slow to build and
easy to get subtly wrong (pinned OBS with its browser source, guacd against FreeRDP 3, an xrdp
desktop with working audio), so they are built here once, reproducibly, and published as images you
build on top of.

**Want to see it work first?** [`examples/quickstart`](examples/quickstart/) is one `docker compose up`:
a desktop with a virtual microphone (and, opt-in, a virtual camera) fed by OBS, which you switch scenes on
over HTTP.

The images are generic. They create no users and carry no site configuration; you add those in your
own image.

## Images

All images are published to `ghcr.io/iarnvidr/<image>`, for `linux/amd64`.

| Image | Use it for | Contents |
|---|---|---|
| [`desktop-base`](desktop-base/) | The base of a remote desktop image | Ubuntu 26.04, xrdp + xorgxrdp, XFCE, PipeWire with the xrdp audio module, ffmpeg, supervisor, tini, and the official Firefox ESR in `/opt/malrunar/firefox` |
| [`obs-runtime`](obs-runtime/) | A desktop that also runs OBS | `desktop-base` + OBS Studio 32.2.0, including its browser source |
| [`obs-control`](obs-control/) | OBS you drive over HTTP | `obs-runtime` + a controller: OBS starts headless with a scene collection generated from a config file, and an HTTP API switches scenes, serves program previews, plays and records clips, reports input levels, controls the output (MPEG-TS over UDP) and makes automatic b-roll. Plugins add routes and scenes; a built-in, optional one records takes ahead of time and plays them into the program. See [docs/obs-control-api.md](docs/obs-control-api.md) |
| [`guacd`](guacd/) | The Guacamole proxy daemon, as a container | guacd 1.6.0 built against FreeRDP 3, with an RDP GDI fix, listening on port 4822 |
| [`guacamole-tunnel`](guacamole-tunnel/) | Several viewers in ONE remote desktop session | A small proxy in front of the Guacamole tunnel endpoints: a user's second viewer joins their running session instead of evicting the first. Its own container; it does not touch `guacd`. Also ships a desktop-picture check and a script that seeds one RDP connection into Guacamole's database |
| [`tail-browser-mcp`](tail-browser-mcp/) | Letting an AI agent drive Firefox | The [Tail](https://github.com/rtf6x/tail-browser-mcp) MCP server, client and Firefox extension in `/opt/malrunar/tail-browser-mcp`. A `FROM scratch` layer you copy into your image |
| [`office-convert`](office-convert/) | Turning Office documents into PDF | A small HTTP service around LibreOffice headless (Impress and Writer filters only, Liberation and Carlito fonts): `POST /convert` takes a .pptx, .ppt, .odp, .key, .docx, .doc or .odt and returns a PDF. One conversion at a time, no state, runs as uid 65534. It has no authentication of its own: keep it on a trusted network or behind an authenticating proxy. See [office-convert/README.md](office-convert/README.md) |
| [`media-bridge`](media-bridge/) | An OBS-driven virtual camera and microphone for any call app in the desktop | A receiver that turns an MPEG-TS/UDP stream into a v4l2loopback camera and a PipeWire microphone, plus host setup, supervisord/systemd examples and audio/browser helpers in `/opt/malrunar/media-bridge`. A `FROM scratch` layer you copy into your image |
| [`node`](node/) | A Node.js runtime in any image | Node.js 24 LTS, the unmodified nodejs.org release, in `/opt/malrunar/node`. A `FROM scratch` layer you copy into your image; it depends on nothing |
| [`work-browser`](work-browser/) | A persistent Firefox for the desktop user | A launcher, an open-URL helper and a supervisord program for the unmodified Firefox of `desktop-base`, with the profile, preferences and policies supplied by you. A `FROM scratch` layer; it needs `desktop-base` only |
| [`session-kit`](session-kit/) | Desktop session tools: workspaces, window placement, session check, default-browser launchers | `malrunar-session` and a supervisord program in `/opt/malrunar/session-kit`: names the XFCE workspaces and places windows on them, restores a Firefox profile's tabs, checks the session and registers the desktop's web browser. A `FROM scratch` layer; it needs `desktop-base` (and `xdotool`, installed by you) and uses the work browser only when that component is present |
| [`thunderbird`](thunderbird/) | A mail client in the desktop | Mozilla's official Thunderbird 158.0.1, **unmodified** (the release tarball, checked against Mozilla's signed checksums), and a supervisord program that keeps it running on a persistent profile. The changes some setups need (an OAuth patch for shared mailboxes, add-ons, policies) are scripts you run at your own build, in `thunderbird/consumer/`. A `FROM scratch` layer; it needs `desktop-base` only |
| [`thunderbird-mcp`](thunderbird-mcp/) | Letting an AI agent work in the mailbox | The [Thunderbird MCP](https://github.com/TKasperczyk/thunderbird-mcp) bridge and add-on in `/opt/malrunar/thunderbird-mcp`, with a wrapper. A `FROM scratch` layer with no Thunderbird in it; it needs the `node` component and talks to a Thunderbird that has the add-on installed |
| [`msteams-mcp`](msteams-mcp/) | A Microsoft Teams MCP server for the desktop | The [msteams-mcp](https://github.com/m0nkmaster/msteams-mcp) MCP server (MIT) at a pinned commit with five build-time patches, a pinned Playwright Firefox and one command (`malrunar-msteams-mcp`): serve, interactive and password+MFA sign-in, cookie sync into the visible browser, a visual browser MCP, and an optional device-code sign-in that is **off** unless you opt in. A `FROM scratch` layer; it needs `node`, `desktop-base` and `work-browser` and says so (exit 78) when one is missing |
| [`teams-service`](teams-service/) | A local, queryable copy of Teams chats and calendar | A PocketBase (pinned, built from source) mirror kept in sync through the `msteams-mcp` package, behind a small bearer-token HTTP API, with a supervisord program. A `FROM scratch` layer; it needs `node` and `msteams-mcp` only |
| [`rusty-teams`](rusty-teams/) | A Microsoft Teams client in the browser (experimental) | A browser port of the [Rusty Teams](https://github.com/danieldaeschle/rusty-teams) client (MIT) at a pinned commit, applied as patches: the UI as WebAssembly, and a native headless `web-backend` that holds the real Teams session (a managed Firefox profile, signed in once) and the call engine and serves them on loopback. A `FROM scratch` layer with a supervisord program; it needs `desktop-base`. Only run against fakes so far |
| [`console-apps`](console-apps/) | Generic console code: the Flectar Mail and Rusty Teams bridges | Python modules (and a manifest of their hashes) for a host aiohttp console to mount next to its own code: the JMAP/CalDAV bridge and mailbox mirror for Flectar Mail, the allow-listed proxy to the `rusty-teams` backend with offline answers, and a call guard. A `FROM scratch` layer with no host code in it; the host interface it relies on is documented in its README |
| [`mcp-gateway`](mcp-gateway/) | Serving stdio MCP servers over HTTP to remote AI clients | A gateway that runs the stdio MCP servers of an operator-supplied catalog as Streamable-HTTP endpoints behind per-key API keys or OIDC access tokens, with a per-tool policy (read, write, destructive), rate limits, an audit log, an optional OAuth registration facade for hosted connectors, key administration and an nginx route generator. Python (standard library, `aiohttp`, `cryptography` for OAuth) and a supervisord program in `/opt/malrunar/mcp-gateway`; every name, prefix and user is a `MALRUNAR_MCP_GATEWAY_*` setting. A `FROM scratch` layer with no MCP servers and no policy in it |
| [`az-mcp-forwarder`](az-mcp-forwarder/) | Using a remote MCP server behind Microsoft Entra ID from a stdio-only client | A stdio MCP server that forwards `tools/list` and `tools/call` to an HTTPS MCP endpoint with a token from the Azure CLI sign-in; address, tenant, audiences and instructions are `MALRUNAR_AZ_MCP_FORWARDER_*` settings. One static Rust binary in `/opt/malrunar/az-mcp-forwarder`, a `FROM scratch` layer |
| [`teams-call`](teams-call/) | Call controls for the signed-in Teams web client | A Firefox add-on, a native-messaging host and a private Unix-socket API that open, join, answer, dial, mute and hang up by operating the visible Teams UI. No Graph calling, app registration or tokens. A `FROM scratch` layer with a supervisord program |
| [`call-guest-tools`](call-guest-tools/) | What runs inside a call guest | A capture and desktop-helper API, audio routing, two Firefox add-ons, a media-check page and a guest media endpoint; every name, address and user is a `MALRUNAR_CALL_GUEST_TOOLS_*` setting. A `FROM scratch` layer |

| [`paseo-runtime`](paseo-runtime/) | Generic upstream Paseo base for your own runtime overlay | Stable upstream Paseo at a pinned digest, version-pinned Codex/Claude Code, in-process Git maintenance; no site policy, plugins or credentials |
| [`agent-dev-base`](agent-dev-base/) | Reusable non-root agent development base | Pinned code-server, Node 24, checksum-verified Dagger v1 CLI and version-pinned Codex/Claude Code; no broker, private skills, user policy or engine socket |

## Using them

Pin by digest in anything you deploy. Tags are listed under [Tags](#tags).

A desktop image with your own user and session:

```dockerfile
FROM ghcr.io/iarnvidr/desktop-base:153.5.1esr
RUN useradd --create-home --shell /bin/bash me
COPY supervisord.conf /etc/supervisor/conf.d/desktop.conf
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/bin/supervisord", "-n"]
```

The same with OBS: use `FROM ghcr.io/iarnvidr/obs-runtime:32.2.0` instead. For OBS driven over HTTP,
run `ghcr.io/iarnvidr/obs-control` as it is (see below).

Run guacd next to your Guacamole web app:

```sh
docker run -d --name guacd -p 4822:4822 ghcr.io/iarnvidr/guacd:1.6.0
```

Add the Tail browser bridge to any image (its server is a Node bundle: add the `node` component too):

```dockerfile
COPY --from=ghcr.io/iarnvidr/tail-browser-mcp:2.0.23 / /
COPY --from=ghcr.io/iarnvidr/node:24.22.1 / /
```

### A virtual camera and microphone for call apps

Run OBS in the desktop (or anywhere on the network), compose what you want to show, and let any
call application in the remote desktop use it as its camera and microphone. The pieces:

- `desktop-base` (or `obs-runtime`) is the desktop: xrdp, XFCE, PipeWire, ffmpeg.
- `media-bridge` receives OBS's MPEG-TS/UDP output and publishes it as a v4l2loopback camera and a
  PipeWire microphone. The camera device is created on the host by `media-bridge/host/setup-v4l2loopback.sh`
  and mapped into the container.
- [`obs-control`](docs/obs-control-api.md) runs OBS headless and drives it over HTTP: it generates the scenes from a config file, sends the program as MPEG-TS/UDP to the bridge, and serves the API that switches scenes, plays clips and starts the stream.

```dockerfile
# the desktop: it only receives the stream (OBS runs in the obs-control container, below)
FROM ghcr.io/iarnvidr/desktop-base:153.5.1esr
COPY --link --from=ghcr.io/iarnvidr/media-bridge:0.1.0 / /
COPY supervisord.conf /etc/supervisor/conf.d/desktop.conf   # your programs, see media-bridge/share/
```

```sh
sudo media-bridge/host/setup-v4l2loopback.sh --label 'Desk camera'   # once, on the host
docker run --device /dev/video10 --group-add "$(stat -c %g /dev/video10)" -p 3389:3389 -p 5004:5004/udp my-desktop
```

See [media-bridge/README.md](media-bridge/README.md) for the settings and the file-output fallback
for hosts that cannot load the kernel module.

Running OBS next to the desktop, with `obs-control`:

```yaml
# compose.yaml
services:
  desktop:                      # your image: FROM desktop-base, COPY --link --from=...media-bridge / /
    build: ./desktop            # and a supervisord program running /opt/malrunar/media-bridge/bin/malrunar-media-bridge
    devices: ["/dev/video10:/dev/video10"]        # the v4l2loopback camera, created on the host first
    environment:
      MALRUNAR_BRIDGE_START_OUTPUT_URL: http://obs:18095/api/start-output   # the bridge asks OBS to start streaming
  obs:
    image: ghcr.io/iarnvidr/obs-control:0.1.0
    shm_size: 512m
    environment:
      MALRUNAR_OBS_CAMERA_URL: https://example.invalid/camera-page          # what the browser source shows
      MALRUNAR_OBS_OUTPUT_URL: udp://desktop:5004?pkt_size=1316             # where the bridge listens
    volumes: ["obs-config:/config"]
    ports: ["127.0.0.1:18095:18095"]                                          # the API and console
volumes:
  obs-config:
```

```sh
curl -fsS http://127.0.0.1:18095/ready                       # OBS is up
curl -fsS -X POST http://127.0.0.1:18095/api/scene/live      # put the camera page on air
curl -fsS -o preview.jpg http://127.0.0.1:18095/api/program-preview.jpg
```

Configuration is a TOML file or `MALRUNAR_OBS_*` variables; the API, the compatibility table with
the controller it came from, and the plugin interface are in
[docs/obs-control-api.md](docs/obs-control-api.md). The end-to-end test that runs exactly this chain
(OBS to the bridge, with audio checked at the virtual microphone) is `obs-control/test/e2e/`.

The camera `url` can be any web camera page, for example a VDO.Ninja view link
(`https://vdo.ninja/?view=<stream-id>&cleanoutput`).

#### Behind an authenticating proxy

obs-control, `guacamole-tunnel`, `teams-service` and `office-convert` do no authentication themselves. The contract is the same in each:

- An authenticating reverse proxy (for example Authelia behind Traefik forward-auth; any gateway works) names the user in headers: `Remote-User`, `Remote-Groups`, `Remote-Name`, `Remote-Email` by default, all configurable.
- The headers are trusted only when the request provably came from the proxy: its address is in a trusted CIDR list, and/or it sends a shared secret header (secret read from a file, two allowed while rotating); with both configured, both must pass.
- With neither configured nothing is trusted, every request is anonymous, and the component logs a warning at start.
- The identity is used for per-user ownership today (obs-control, `guacamole-tunnel`) or only logged (`office-convert`); richer group rules can build on it later.
- All four share one module, `tools/identity/` (vendored into each component by `scripts/sync-identity.sh`), so the rules and the test vectors are identical.

Setup, variables and a Traefik example: [obs-control](docs/obs-control-api.md#behind-an-authenticating-proxy),
[guacamole-tunnel](guacamole-tunnel/README.md#behind-an-authenticating-proxy),
[teams-service](teams-service/README.md#behind-an-authenticating-proxy),
[office-convert](office-convert/README.md#behind-an-authenticating-proxy).

### Firefox

`desktop-base` ships Mozilla's official Firefox ESR unmodified, with no policies, extensions or
preferences. Customise it in your own image, for example with
`/opt/malrunar/firefox/distribution/policies.json`. A customised Firefox is a modified build under
[Mozilla's trademark policy](https://www.mozilla.org/foundation/trademarks/distribution-policy/),
and that applies to your image, not this one.

### Thunderbird

The same holds for [`thunderbird`](thunderbird/): it is Mozilla's latest stable release as Mozilla builds it.
Policies, add-ons and the OAuth patch for shared mailboxes are not in the image; `thunderbird/consumer/`
has the scripts (and a Dockerfile snippet in its README) that you run in your own build, and CI applies them
to a copy of the unmodified release in a throwaway image that is never published.

## Apps

Not everything here is an image. [`apps/desktop-wrapper`](apps/desktop-wrapper/) is a macOS desktop
app (Tauri) that wraps one website in a window of its own, with native notifications; its name,
address, bundle id and icon come from a configuration file. It is built by its own workflow
(`.github/workflows/desktop-wrapper.yml`) and is not published as an image.

## Composing a desktop

A product image is `desktop-base` plus an explicit list of components. Every component is opt-in:
none pulls in another, each says in its README what it needs, and its smoke test checks that. Two
examples of how the parts combine (no product is implied; take the rows you need):

| Component | Kind | Needs | A calls desktop | A work desktop |
|---|---|---|---|---|
| [`desktop-base`](desktop-base/) | base image (`FROM`) | nothing | yes | yes |
| [`obs-runtime`](obs-runtime/) | base image (`FROM`, instead of `desktop-base`) | `desktop-base` | only if OBS runs in the desktop | no |
| [`obs-control`](obs-control/) | its own container | nothing | yes, next to the desktop | no |
| [`guacd`](guacd/) | its own container | nothing | yes, with a Guacamole web app | yes, with a Guacamole web app |
| [`guacamole-tunnel`](guacamole-tunnel/) | its own container | a Guacamole web app and a proxy that sets an identity header (no component of this repository) | optional, when several people watch the same desktop | optional |
| [`office-convert`](office-convert/) | its own container | nothing | no | optional, next to the desktop |
| [`media-bridge`](media-bridge/) | component (`COPY --from`) | `desktop-base` | yes | no |
| [`node`](node/) | component (`COPY --from`) | nothing | optional | optional |
| [`tail-browser-mcp`](tail-browser-mcp/) | component (`COPY --from`) | `node` at run time | optional | optional |
| [`work-browser`](work-browser/) | component (`COPY --from`, with a supervisord program) | `desktop-base` | optional | yes |
| [`session-kit`](session-kit/) | component (`COPY --from`, with a supervisord program) | `desktop-base`, `xdotool` for window tools; `work-browser` optional | yes (workspaces, session check) | yes (with `work-browser`: reopen tabs, default browser) |
| [`thunderbird`](thunderbird/) | component (`COPY --from`, with a supervisord program) | `desktop-base` | no | optional (a mail client) |
| [`thunderbird-mcp`](thunderbird-mcp/) | component (`COPY --from`) | `node` at run time; a Thunderbird with its add-on installed (for example `thunderbird`) | no | optional (agent access to the mailbox) |
| [`msteams-mcp`](msteams-mcp/) | component (`COPY --from`) | `node`, `desktop-base`, `work-browser`; `tail-browser-mcp` only for one optional backend | optional | optional |
| [`teams-service`](teams-service/) | component (`COPY --from`, with a supervisord program) | `node`, `msteams-mcp` (not `desktop-base`) | optional | optional |
| [`rusty-teams`](rusty-teams/) | component (`COPY --from`, with a supervisord program) | `desktop-base` (Firefox, a display for the one-time sign-in); a web server in front | for the sign-in | optional |
| [`console-apps`](console-apps/) | component (files taken from the image and mounted into a host console) | a host console that provides the interface in its README; `aiohttp` | no | optional |
| [`mcp-gateway`](mcp-gateway/) | component (`COPY --from`, with a supervisord program) | `python3` 3.11+ with `aiohttp` (and `cryptography` for OAuth); the stdio MCP servers it serves, from you | no | optional |
| [`az-mcp-forwarder`](az-mcp-forwarder/) | component (`COPY --from`) | the Azure CLI, signed in, from you | no | optional |
| [`teams-call`](teams-call/) | component (`COPY --from`, with a supervisord program) | `python3` with `aiohttp`; a Firefox that accepts an unsigned local add-on | yes, for Firefox | optional |
| [`call-guest-tools`](call-guest-tools/) | component (`COPY --from`, with a supervisord program) | `python3`, `ffmpeg`, PipeWire/Pulse tools; see its README | for recording and the add-ons | optional |

```dockerfile
# a calls desktop: it receives the stream OBS (in its own container) sends, for a call app to use
FROM ghcr.io/iarnvidr/desktop-base:153.5.1esr
COPY --link --from=ghcr.io/iarnvidr/media-bridge:0.1.0 / /
# your user, session and supervisord programs on top

# a work desktop: a persistent Firefox and nothing else
FROM ghcr.io/iarnvidr/desktop-base:153.5.1esr
COPY --link --from=ghcr.io/iarnvidr/work-browser:0.1.0 / /
# your user (MALRUNAR_WORK_BROWSER_USER), policies and preferences on top, see work-browser/README.md

# a work desktop with a mail client an agent can use: the components you ask for and nothing more
FROM ghcr.io/iarnvidr/desktop-base:153.5.1esr
COPY --link --from=ghcr.io/iarnvidr/thunderbird:158.0.1 / /
COPY --link --from=ghcr.io/iarnvidr/node:24.22.1 / /
COPY --link --from=ghcr.io/iarnvidr/thunderbird-mcp:0.7.4 / /
# your user (MALRUNAR_THUNDERBIRD_USER) and, if you want the add-on installed, the policy fragment, see thunderbird-mcp/README.md
```

Components that run a program as part of the desktop (`work-browser`, `thunderbird`) ship it as a supervisord
fragment, `/etc/supervisor/conf.d/malrunar-<component>.conf`, which is in the image exactly when the
component was copied in. The convention is in [CONVENTIONS.md](CONVENTIONS.md#supervisord-programs-of-components).
Add `node` next to anything that runs JavaScript, such as `tail-browser-mcp`:

```dockerfile
COPY --link --from=ghcr.io/iarnvidr/node:24.22.1 / /
ENV PATH=/opt/malrunar/node/bin:$PATH
```

## Build and deploy tools

[`tools/`](tools/README.md) holds the generic tooling used to build and ship composed images:
parent-chained content hashing for any Dockerfile build graph (`scripts/malrunar_image.py graph`),
delivery of an image to a Docker host that already has most of its layers (pinned `docker pussh`
with a `save`/`load` fallback), assembly of a base plus an explicit component list, and an image
equivalence comparison. Each tool is opt-in and works on its own; registries, hosts and image lists
come from arguments or a manifest. They are not images, so they are not in the table above.

## Reviewed and not included

While building these images, the session scripts of a call desktop were reviewed and deliberately
left out: they are specific to one deployment (a fixed user name, fixed paths, secrets handling and
Firefox policies tied to one set of sites). Their generic parts are already covered by `desktop-base`
and `obs-runtime`; the rest belongs in your own image on top of them.

## Tags

Each image gets two tags:

- `<version>`, the main upstream version, for example `guacd:1.6.0`. It moves when the image is
  rebuilt with newer pins.
- `h-<hash>`, a hash of everything the image is built from: its recipe, its pins and its parent
  image. The same hash means the same inputs, so an `h-` tag is never rebuilt or moved.

## How the images are built

Every input is pinned: base images by digest, Ubuntu and Debian packages through a dated
[snapshot.ubuntu.com](https://snapshot.ubuntu.com/) or
[snapshot.debian.org](https://snapshot.debian.org/) archive, downloads by sha256 and git sources
by commit. The pins live in [`pins.env`](pins.env) and each image's `pins.env`.
The scheduled [pin workflow](.github/workflows/weekly.yml) checks stable Paseo,
Codex and Claude Code nightly, and refreshes the broader base pins every
Monday. It opens a pull request listing which images would be republished;
unchanged hashes are reused. This automation requires repository variable
`CI_APP_ID` and secret `CI_APP_PRIVATE_KEY` for the scoped GitHub App; without
those credentials it fails closed. The standalone updater works without any
GitHub credentials:

```sh
python3 -I scripts/bump_agent_runtimes.py --dry-run
python3 -I scripts/bump_agent_runtimes.py        # updates checked-in pins; review and push a PR
```

The nightly task **does not automatically deploy** private Home/RK or agent
containers. After a green PR and merge, `publish.yml` promotes the same
tested images by content hash and signs the published digests. If no accepted
PR candidate exists, dispatch `publish.yml` on `main` with
`trusted_rebuild=true` to build a new, unpublished hash. Published `h-` tags
are never rebuilt or moved. Private consumers must adopt the new signed
digests and perform their own rollout checks.

Independently, [nightly-agent-images.yml](.github/workflows/nightly-agent-images.yml)
builds **both** public agent images from the newest stable upstream pins every
night, even before a dependency PR merges. The resulting registry images have
unique `nightly-YYYYMMDD-<run>-<attempt>` tags. They are smoke-tested by the
exact registry digest, signed, and then given the finished nightly tag. This
preview lane needs only `GITHUB_TOKEN` and never modifies the stable `h-` tags
or any private deployment. For production, use the separately PR-gated signed
release digest, not an unreviewed nightly preview.

Builds run on GitHub-hosted runners: pull requests build and smoke-test the images they change, and
pushes to `main` publish them. An image's hash covers only the pins its Dockerfile uses, so the weekly
pin update republishes only the images it actually changes. Each published image has an SBOM, a provenance attestation and a keyless
[cosign](https://github.com/sigstore/cosign) signature. To check the signature:

```sh
cosign verify ghcr.io/iarnvidr/guacd@sha256:<digest> \
  --certificate-identity https://github.com/iarnvidr/malrunar/.github/workflows/publish.yml@refs/heads/main \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## Building locally

You need Docker with buildx. Build `desktop-base` before `obs-runtime` and `obs-runtime` before `obs-control`.

```sh
scripts/build.sh guacd --load && scripts/smoke.sh guacd
scripts/build.sh desktop-base --load && scripts/build.sh obs-runtime --load && scripts/build.sh obs-control --load && scripts/smoke.sh obs-control
scripts/build.sh media-bridge --load && scripts/smoke.sh media-bridge   # the smoke test needs desktop-base built
scripts/build.sh office-convert --load && scripts/smoke.sh office-convert
scripts/build.sh guacamole-tunnel --load && scripts/smoke.sh guacamole-tunnel
scripts/build.sh node --load && scripts/smoke.sh node
scripts/build.sh work-browser --load && scripts/smoke.sh work-browser   # the smoke test needs desktop-base built
scripts/build.sh node --load && scripts/build.sh thunderbird --load && scripts/smoke.sh thunderbird   # needs desktop-base and node built
scripts/build.sh thunderbird-mcp --load && scripts/smoke.sh thunderbird-mcp   # needs desktop-base, node and thunderbird built
scripts/build.sh msteams-mcp --load && scripts/smoke.sh msteams-mcp     # the smoke test needs desktop-base, node and work-browser built
scripts/build.sh teams-service --load && scripts/smoke.sh teams-service # the smoke test needs desktop-base, node and msteams-mcp built
scripts/build.sh rusty-teams --load && scripts/smoke.sh rusty-teams     # needs desktop-base built; the build takes about 40 minutes and several GB of disk
scripts/build.sh console-apps --load && scripts/smoke.sh console-apps   # needs nothing built; the unit tests run in a throwaway Ubuntu image with python3-aiohttp
scripts/build.sh mcp-gateway --load && scripts/smoke.sh mcp-gateway     # needs nothing built; the unit tests run in a throwaway Ubuntu image with python3-aiohttp and python3-cryptography
scripts/build.sh az-mcp-forwarder --load && scripts/smoke.sh az-mcp-forwarder # needs nothing built; the build runs fmt, clippy and the cargo tests
scripts/build.sh teams-call --load && scripts/smoke.sh teams-call       # the smoke test needs node built
scripts/build.sh call-guest-tools --load && scripts/smoke.sh call-guest-tools # needs nothing built
python3 -m unittest discover -s scripts/test    # hashes and pull request planning, and the tests of tools/
python3 scripts/malrunar_image.py tags guacd    # the tags this checkout would publish
```

No Docker on your machine? `scripts/ci-try.sh <component>` runs the build and tests of the components you
changed on GitHub Actions and prints what failed (see [CONVENTIONS.md](CONVENTIONS.md#no-local-docker-use-scriptsci-trysh);
free for this public repository, but counted against the minutes of a private copy, so name only what you changed).

To add or change an image, see [CONVENTIONS.md](CONVENTIONS.md).

## Licences

The build recipes are Apache-2.0 ([LICENSE](LICENSE), [NOTICE](NOTICE)). The images contain
third-party software under its own licences, listed in [THIRD_PARTY.md](THIRD_PARTY.md). Among them
are OBS Studio (GPL-2.0), the Chromium Embedded Framework bundled with it, FreeRDP and Guacamole
(Apache-2.0), Firefox and Thunderbird (MPL-2.0), Tail and thunderbird-mcp (MIT). `media-bridge` and `work-browser` add only scripts; `thunderbird` adds Mozilla's unmodified Thunderbird (MPL-2.0) and scripts, and `thunderbird-mcp` adds the upstream bridge and add-on (MIT); `msteams-mcp` adds the msteams-mcp package (MIT) with its npm dependencies and Playwright's Firefox build (MPL-2.0); `teams-service` adds PocketBase (MIT) and its Go modules; `rusty-teams` adds the Rusty Teams client (MIT) with its Rust crates, the prebuilt WebRTC library and the vendored GPUI code (mostly Apache-2.0); `console-apps` and `mcp-gateway` add Python modules of their own (Apache-2.0) and no third-party code; `teams-call` adds its own Python and JavaScript (Apache-2.0) and no third-party code; `node` adds the unmodified Node.js release (MIT); `office-convert` adds LibreOffice (MPL-2.0 and others) and its own Python script; `obs-control` adds Python code of its own (Apache-2.0) and aiohttp and websockets. The images keep each Ubuntu package's copyright file.
The exact OBS package and its source are attached to the `obs-<debian version>` release (with `~` written as `-`).
