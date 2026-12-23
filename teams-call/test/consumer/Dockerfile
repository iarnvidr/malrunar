# Test consumer for teams-call, built by test/smoke.sh: the pinned Ubuntu image with the declared runtime (python3 with
# aiohttp, util-linux) and the component; node (the node component) and jsdom are for the tests only.
ARG UBUNTU_IMAGE
ARG NODE_REF
ARG TEAMS_CALL_IMAGE
FROM ${NODE_REF} AS node
FROM ${TEAMS_CALL_IMAGE} AS component

FROM ${UBUNTU_IMAGE}
SHELL ["/bin/bash", "-euo", "pipefail", "-c"]
ARG APT_SNAPSHOT
RUN --mount=type=bind,source=scripts,target=/scripts \
    . /scripts/apt-snapshot.sh; \
    malrunar_snapshot_enable; \
    malrunar_retry malrunar_apt install -y --no-install-recommends python3 python3-aiohttp util-linux ca-certificates; \
    malrunar_snapshot_disable
COPY --link --from=node / /
ENV PATH=/opt/malrunar/node/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
COPY package.json package-lock.json /opt/test-deps/
RUN cd /opt/test-deps && npm ci --ignore-scripts --no-audit --no-fund
ENV NODE_PATH=/opt/test-deps/node_modules
COPY --link --from=component / /
USER 65534:65534
WORKDIR /tmp
