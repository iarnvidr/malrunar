# call-guest-tools: the tools that run inside a call guest (a VM or a desktop container), as a component image.
#
# The image is FROM scratch and holds only /opt/malrunar/call-guest-tools and the supervisord fragment
# /etc/supervisor/conf.d/malrunar-call-guest-tools.conf. No apt, downloads or compilation take place. Consumers copy it in:
#   COPY --link --from=ghcr.io/iarnvidr/call-guest-tools:<tag> / /
FROM scratch AS component
COPY --link LICENSE README.md capture-api.py route-call-audio xrdp-audio /opt/malrunar/call-guest-tools/
COPY --link bin/ /opt/malrunar/call-guest-tools/bin/
COPY --link endpoint/ /opt/malrunar/call-guest-tools/endpoint/
COPY --link systemd/ /opt/malrunar/call-guest-tools/systemd/
COPY --link media-check/ /opt/malrunar/call-guest-tools/media-check/
COPY --link firefox-audio/ /opt/malrunar/call-guest-tools/firefox-audio/
COPY --link firefox-practice/ /opt/malrunar/call-guest-tools/firefox-practice/
COPY --link etc/ /etc/
