# mcp-gateway: a gateway that serves stdio MCP servers as Streamable-HTTP MCP endpoints behind API keys or OAuth access tokens,
# as a component image.
#
# The image is FROM scratch and holds only:
#   /opt/malrunar/mcp-gateway/            the gateway (Python: the standard library, aiohttp, and cryptography when OAuth is on), its
#                                         key administration CLI, an nginx route generator, a conformance runner and examples
#   /opt/malrunar/mcp-gateway/bin/        malrunar-mcp-gateway (the supervisord program's script) and malrunar-mcp-gateway-admin
#   /etc/supervisor/conf.d/malrunar-mcp-gateway.conf   the supervisord program (the supervisor.d convention, CONVENTIONS.md)
# No apt, downloads or compilation take place, so there is nothing to pin beyond the recipe itself. The interpreter (Python 3.11 or
# newer) and its aiohttp (and cryptography) come from the image the component is copied into, as README.md says. Consumers copy it in:
#   COPY --link --from=ghcr.io/iarnvidr/mcp-gateway:<tag> / /
FROM scratch AS component
COPY --link LICENSE README.md /opt/malrunar/mcp-gateway/
COPY --link gateway.py admin.py catalog.py enrich.py facade.py keystore.py limits.py oauthdeny.py oidc.py policy.py relay.py stateless.py nginx_routes.py conformance.py /opt/malrunar/mcp-gateway/
COPY --link bin/ /opt/malrunar/mcp-gateway/bin/
COPY --link examples/ /opt/malrunar/mcp-gateway/examples/
COPY --link etc/ /etc/
