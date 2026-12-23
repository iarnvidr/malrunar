# Test only, never published: the component copied into the bare Ubuntu image, the way a consumer uses it. The Azure CLI is
# a shell script (test/consumer/az) that only prints a fake token or a "not signed in" message.
ARG AZ_MCP_FORWARDER_IMAGE
ARG UBUNTU_IMAGE
FROM ${AZ_MCP_FORWARDER_IMAGE} AS component

FROM ${UBUNTU_IMAGE}
COPY --from=component / /
COPY --chmod=755 az /usr/local/bin/az
