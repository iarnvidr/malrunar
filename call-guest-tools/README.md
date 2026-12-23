# call-guest-tools

Tools that run inside a call guest: the VM or desktop container in which a browser-based call app runs.

| Path under `/opt/malrunar/call-guest-tools` | What it is |
|---|---|
| `capture-api.py`, `bin/malrunar-call-guest-tools` | A small HTTP API: session recording (screen and audio), playback, levels, listen-in, camera preview, the desktop browser profile, a practice folder, file upload. Run by the supervisord program |
| `route-call-audio`, `xrdp-audio` | PipeWire/PulseAudio routing for a container desktop with xrdp |
| `firefox-audio/`, `firefox-practice/` | Firefox add-on sources (unsigned; pack and install them with your own policy): switch the call app's microphone processing off and report WebRTC latency; load practice files into a chat page |
| `media-check/` | A page that shows what the browser sees of camera and microphone |
| `systemd/` | Units for the media-check page and the media receiver |
| `endpoint/` | A guest media endpoint: `media-receiver` (MPEG-TS over UDP into a virtual camera and microphone), xrdp session start, audio tuning and PAM helper, browser policies, `test-media-paths` |

## Dependencies

Nothing is installed by the component. Each tool needs what it calls, from the image or guest it is copied into:
`python3` (capture API, media-check), `bash`, `ffmpeg`, `pactl`, `xdpyinfo`, `setpriv`; `thunar` to open a folder;
PipeWire with `pipewire-module-xrdp` (`pw-cli`, `pw-metadata`) for xrdp audio; `curl`, a v4l2loopback device and
`v4l2-ctl` for the media endpoint.

## Audio and network contract

The tools expect a microphone source named `obs_virtual_mic`, a sink `call_out` with its monitor and, for xrdp, the
sink `xrdp-sink`. The add-ons call the capture API at `127.0.0.1:8091`; keep `..._CAPTURE_PORT` at 8091 if you use
them. The add-on ids are `audio-passthrough@malrunar-call-guest-tools.invalid` and
`practice-loader@malrunar-call-guest-tools.invalid`.

The API has no login. By default it listens on loopback and admits only loopback. To let a console on another host
use it, set `..._CAPTURE_BIND` and `..._CAPTURE_ALLOWED_ADDRESS` on a network you trust.

## Settings

Every name starts with `MALRUNAR_CALL_GUEST_TOOLS_`. A missing required setting or an invalid number or profile
name ends the program with status 78 and names the setting.

### Capture API and its launcher

| Setting | Default | Meaning |
|---|---|---|
| `MALRUNAR_CALL_GUEST_TOOLS_USER` | required when started as root | Desktop user the capture API runs as; its home is used for the paths below |
| `MALRUNAR_CALL_GUEST_TOOLS_ENABLED` | `1` | `0` stops the supervisord program from starting |
| `MALRUNAR_CALL_GUEST_TOOLS_DISPLAY` | `:0` | X display to record and to open windows on |
| `MALRUNAR_CALL_GUEST_TOOLS_CAPTURE_BIND` | `127.0.0.1` | Listen address |
| `MALRUNAR_CALL_GUEST_TOOLS_CAPTURE_PORT` | `8091` | Listen port |
| `MALRUNAR_CALL_GUEST_TOOLS_CAPTURE_ALLOWED_ADDRESS` | `127.0.0.1` | The one address that may use the whole API |
| `MALRUNAR_CALL_GUEST_TOOLS_RECORDINGS` | `/var/lib/call-recordings` | Recordings folder; it must be a mount point |
| `MALRUNAR_CALL_GUEST_TOOLS_STATE_FILE` | `/run/malrunar-call-guest-tools/state.json` | Active-session state |
| `MALRUNAR_CALL_GUEST_TOOLS_MIN_FREE_BYTES` | `8589934592` | Recording stops below this free space |
| `MALRUNAR_CALL_GUEST_TOOLS_SEGMENT_SECONDS` | `600` | Recording segment length |
| `MALRUNAR_CALL_GUEST_TOOLS_REMUX_TIMEOUT_SECONDS` | `300` | Time limit for a playback remux |
| `MALRUNAR_CALL_GUEST_TOOLS_VIDEO_DEVICE` | `/dev/video10` | Virtual camera (also the media receiver's output) |
| `MALRUNAR_CALL_GUEST_TOOLS_DEFAULT_PROFILE` | `owner` | Browser profile in use until someone switches |
| `MALRUNAR_CALL_GUEST_TOOLS_BROWSER_STATE` | `~/.config/malrunar-call-guest-tools` | Profile, pid and URL-queue files shared with your browser launcher |
| `MALRUNAR_CALL_GUEST_TOOLS_PRACTICE_DIR` | `~/Practice` | Practice folder (must exist to be written) |
| `MALRUNAR_CALL_GUEST_TOOLS_GTK_BOOKMARKS` | `~/.config/gtk-3.0/bookmarks` | File picker bookmarks |
| `MALRUNAR_CALL_GUEST_TOOLS_FILES_DIR` | `~/Call files` | Uploaded files, one folder per profile |

### Media endpoint

| Setting | Default | Meaning |
|---|---|---|
| `MALRUNAR_CALL_GUEST_TOOLS_CONTROLLER_URL` | required | Base URL of the sender's controller; the receiver posts `/api/start-output` to it |
| `MALRUNAR_CALL_GUEST_TOOLS_VIDEO_NR` | `10` | v4l2 device number when `..._VIDEO_DEVICE` is unset |
| `MALRUNAR_CALL_GUEST_TOOLS_UDP_BIND` | `0.0.0.0` | Address the stream is received on |
| `MALRUNAR_CALL_GUEST_TOOLS_UDP_PORT` | `18096` | UDP port of the stream |
| `MALRUNAR_CALL_GUEST_TOOLS_INPUT_TIMEOUT_US` | `5000000` | Input silence before the decoder is reopened |
| `MALRUNAR_CALL_GUEST_TOOLS_RDP_USER` | required | The only user the PAM helper accepts |
| `MALRUNAR_CALL_GUEST_TOOLS_RDP_SECRET_FILE` | required | File holding that user's RDP password |
| `MALRUNAR_CALL_GUEST_TOOLS_CAMERA_DEVICE` | `/dev/video10` | `test-media-paths`: camera |
| `MALRUNAR_CALL_GUEST_TOOLS_SPEAKER_SINK` | `xrdp-sink` | `test-media-paths`: speaker |
| `MALRUNAR_CALL_GUEST_TOOLS_MICROPHONE_SOURCE` | `obs_virtual_mic` | `test-media-paths`: microphone |
| `MALRUNAR_CALL_GUEST_TOOLS_MEDIA_CHECK_PORT` | `8082` | media-check unit: port |
| `MALRUNAR_CALL_GUEST_TOOLS_MEDIA_CHECK_BIND` | `127.0.0.1` | media-check unit: address |
| `MALRUNAR_CALL_GUEST_TOOLS_MEDIA_CHECK_DIR` | `/opt/malrunar/call-guest-tools/media-check` | media-check unit: folder served |

## Installing the endpoint in a guest

Copy `/opt/malrunar/call-guest-tools` to the same path in the guest. Install `systemd/media-receiver.service` as a
user unit and put the settings in `~/.config/malrunar-call-guest-tools/endpoint.env`. Install `endpoint/xrdp-startwm.sh`
as the xrdp window manager script and `endpoint/xrdp-sesman.pam` as `/etc/pam.d/xrdp-sesman`, with the two RDP
settings in `/etc/malrunar-call-guest-tools/xrdp.env` (the helper must be root-owned). Replace `@PYTHON@` in
`systemd/media-check.service`. The browser policy files go wherever your browser reads managed policies.

## Tests

`scripts/build.sh call-guest-tools --load && scripts/smoke.sh call-guest-tools` builds the component and runs the
Python, add-on (`node --test`) and script tests in a throwaway consumer image.
