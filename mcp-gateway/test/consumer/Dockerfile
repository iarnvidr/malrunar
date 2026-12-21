# Test consumer for the mcp-gateway component, built by test/smoke.sh: the pinned Ubuntu image with exactly the runtime the
# component declares (python3, aiohttp and cryptography, from the root APT_SNAPSHOT) plus the component, and nothing else.
ARG UBUNTU_IMAGE
ARG MCP_GATEWAY_IMAGE
FROM ${MCP_GATEWAY_IMAGE} AS component

FROM ${UBUNTU_IMAGE}
SHELL ["/bin/bash", "-euo", "pipefail", "-c"]
ARG APT_SNAPSHOT
RUN --mount=type=bind,source=scripts,target=/scripts \
    . /scripts/apt-snapshot.sh; \
    malrunar_snapshot_enable; \
    malrunar_retry malrunar_apt install -y --no-install-recommends python3 python3-aiohttp python3-cryptography util-linux; \
    malrunar_snapshot_disable
COPY --link --from=component / /
USER 65534:65534
WORKDIR /tmp
