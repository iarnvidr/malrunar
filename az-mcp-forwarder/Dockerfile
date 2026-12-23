# az-mcp-forwarder: a stdio MCP server that forwards tools/list and tools/call to a remote HTTPS MCP endpoint, signing each
# request with an access token from the Azure CLI sign-in of the image it is copied into (README.md).
#
# The image is FROM scratch and holds only:
#   /opt/malrunar/az-mcp-forwarder/bin/az-mcp-forwarder   one static (musl) binary
#   /opt/malrunar/az-mcp-forwarder/README.md, LICENSE, SOURCE.txt, THIRD-PARTY.txt, licenses/
# It does not contain the Azure CLI: the image it is copied into provides `az` on PATH and the sign-in. Consumers copy it in:
#   COPY --link --from=ghcr.io/iarnvidr/az-mcp-forwarder:<tag> / /
#
# The build images are pinned by digest (pins.env) and the crates by Cargo.lock (--locked). Crates are fetched in one step;
# formatting, clippy, the tests (a mock endpoint and a fake `az` on loopback) and the build run without network access.
ARG RUST_IMAGE
ARG PYTHON_IMAGE

FROM ${RUST_IMAGE} AS build
SHELL ["/bin/sh", "-euc"]
ENV CARGO_TERM_COLOR=never CARGO_TARGET_DIR=/build
WORKDIR /src
COPY Cargo.toml Cargo.lock rust-toolchain.toml rustfmt.toml ./
RUN rustup component add rustfmt clippy
COPY src/ src/
COPY test/ test/
RUN cargo fetch --locked
RUN --network=none \
    cargo fmt --check; \
    cargo clippy --locked --offline --all-targets -- -D warnings; \
    cargo test --locked --offline; \
    cargo build --release --locked --offline; \
    install -D -m 0755 /build/release/az-mcp-forwarder /out/az-mcp-forwarder; \
    host="$(rustc -vV | sed -n 's/^host: //p')"; \
    cargo metadata --format-version 1 --locked --offline --filter-platform "$host" > /out/metadata.json; \
    printf 'az-mcp-forwarder built from az-mcp-forwarder/ of https://github.com/iarnvidr/malrunar\ncrates: Cargo.lock, --locked\n%s\ntarget: %s, statically linked with musl\n' \
        "$(rustc --version)" "$host" > /out/SOURCE.txt

# The licence files of every crate linked into the binary.
FROM ${PYTHON_IMAGE} AS licenses
COPY --from=build /usr/local/cargo/registry/src/ /usr/local/cargo/registry/src/
COPY --from=build /out/metadata.json /tmp/metadata.json
COPY scripts/rust-licenses.py /scripts/rust-licenses.py
RUN python3 /scripts/rust-licenses.py az-mcp-forwarder /out < /tmp/metadata.json

FROM scratch AS component
COPY --link --from=build /out/az-mcp-forwarder /opt/malrunar/az-mcp-forwarder/bin/az-mcp-forwarder
COPY --link --from=build /out/SOURCE.txt /opt/malrunar/az-mcp-forwarder/SOURCE.txt
COPY --link --from=licenses /out/ /opt/malrunar/az-mcp-forwarder/
COPY --link LICENSE README.md /opt/malrunar/az-mcp-forwarder/
COPY --link licenses/musl-MIT.txt /opt/malrunar/az-mcp-forwarder/licenses/musl-MIT.txt
