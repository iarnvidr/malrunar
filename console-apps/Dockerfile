# console-apps: generic console code (Flectar Mail and Rusty Teams bridges) as a component image.
#
# The image is FROM scratch and holds only /opt/malrunar/console-apps: Python modules that a host console loads as
# flat files (`import flectar`, `import rteams`, ...), LICENSE, README.md and manifest.json (each module with its sha256
# and the host-interface version it needs). A deployment takes the files from the image by digest and bind-mounts them
# next to or over the host's own copies; nothing is rebuilt. No apt, downloads or compilation take place, so there is
# nothing to pin beyond the recipe itself. The host interface the modules rely on is in README.md.
#   COPY --link --from=ghcr.io/iarnvidr/console-apps:<tag> / /
FROM scratch AS component
COPY --link LICENSE README.md manifest.json /opt/malrunar/console-apps/
COPY --link flectar.py flectar_jmap.py flectar_caldav.py flectar_mirror.py rteams.py bundle_serve.py console_apps_host.py cache_mcp.py flectar_files.py /opt/malrunar/console-apps/
