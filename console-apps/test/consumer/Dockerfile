# Test consumer for the console-apps component, built by test/smoke.sh: the pinned Ubuntu image with exactly the
# runtime the component declares (python3 and aiohttp, from the root APT_SNAPSHOT) plus the component, and nothing
# else. There is no host console in it: the unit tests bring stand-in host modules (test/fakehost).
ARG UBUNTU_IMAGE
ARG CONSOLE_APPS_IMAGE
FROM ${CONSOLE_APPS_IMAGE} AS component

FROM ${UBUNTU_IMAGE}
SHELL ["/bin/bash", "-euo", "pipefail", "-c"]
ARG APT_SNAPSHOT
RUN --mount=type=bind,source=scripts,target=/scripts \
    . /scripts/apt-snapshot.sh; \
    malrunar_snapshot_enable; \
    malrunar_retry malrunar_apt install -y --no-install-recommends python3 python3-aiohttp; \
    malrunar_snapshot_disable
COPY --link --from=component / /
USER 65534:65534
WORKDIR /tmp
