# Test consumer for the call-guest-tools component, built by test/smoke.sh: the pinned Ubuntu image with python3, ffmpeg
# and nodejs (for the add-on tests) from the root APT_SNAPSHOT, plus the component.
ARG UBUNTU_IMAGE
ARG GUEST_TOOLS_IMAGE
FROM ${GUEST_TOOLS_IMAGE} AS component

FROM ${UBUNTU_IMAGE}
SHELL ["/bin/bash", "-euo", "pipefail", "-c"]
ARG APT_SNAPSHOT
RUN --mount=type=bind,source=scripts,target=/scripts \
    . /scripts/apt-snapshot.sh; \
    malrunar_snapshot_enable; \
    malrunar_retry malrunar_apt install -y --no-install-recommends python3 ffmpeg nodejs util-linux; \
    malrunar_snapshot_disable
COPY --link --from=component / /
USER 65534:65534
WORKDIR /tmp
