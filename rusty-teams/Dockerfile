# rusty-teams: a Microsoft Teams client for the browser, as a component image. Rusty Teams
# (danieldaeschle/rusty-teams, MIT) is a native Rust/GPUI Teams client; the patches of patches/ port its UI to
# run in a browser as WebAssembly and add `web-backend`, a native headless process that holds the real Teams
# session (a managed browser profile) and the real call engine and serves both to the page on loopback.
#
# The image is FROM scratch and holds only:
#   /opt/malrunar/rusty-teams/web/      the browser bundle: index.html, web_app.js, web_app_bg.wasm (+ .br, .gz),
#                                       NotoColorEmoji.ttf
#   /opt/malrunar/rusty-teams/bin/      web-backend, start (the supervisord program), sign-in (one-time sign-in)
#   /opt/malrunar/rusty-teams/lib/      the shell helpers of start and sign-in
#   /opt/malrunar/rusty-teams/README.md, LICENSE, SOURCE.txt, THIRD-PARTY.txt, licenses/
#   /etc/supervisor/conf.d/malrunar-rusty-teams.conf   the one supervisord program of the component
# It needs `desktop-base` (Firefox, the shared libraries of the backend, a display for the sign-in), which a
# consumer adds with its own COPY --link --from lines:
#   COPY --link --from=ghcr.io/iarnvidr/rusty-teams:<tag> / /
#
# Everything is pinned (pins.env): upstream by commit (asserted) and the tree its patches produce (asserted),
# Rust, wasm-bindgen and the prebuilt WebRTC library by sha256, crates by upstream's Cargo.lock (--locked), the
# build base by digest, apt by a snapshot date. The build downloads nothing else: the crates are fetched in one
# step, both builds run without network access.
ARG BUILD_IMAGE

# The downloads: kept in a stage of their own so they are neither a layer of the build stage nor run anything.
FROM scratch AS downloads
ARG RUST_VERSION
ARG WASM_BINDGEN_VERSION
ARG LIBWEBRTC_TAG
ADD https://static.rust-lang.org/dist/rust-${RUST_VERSION}-x86_64-unknown-linux-gnu.tar.xz /rust.tar.xz
ADD https://static.rust-lang.org/dist/rust-std-${RUST_VERSION}-wasm32-unknown-unknown.tar.xz /rust-std-wasm32.tar.xz
ADD https://github.com/wasm-bindgen/wasm-bindgen/releases/download/${WASM_BINDGEN_VERSION}/wasm-bindgen-${WASM_BINDGEN_VERSION}-x86_64-unknown-linux-musl.tar.gz /wasm-bindgen.tar.gz
ADD https://github.com/livekit/rust-sdks/releases/download/${LIBWEBRTC_TAG}/webrtc-linux-x64-release.zip /libwebrtc.zip

FROM ${BUILD_IMAGE} AS toolchain
SHELL ["/bin/bash", "-euo", "pipefail", "-c"]
ARG BUILD_APT_SNAPSHOT
ARG RUST_SHA256
ARG RUST_STD_WASM32_SHA256
ARG WASM_BINDGEN_SHA256
ARG LIBWEBRTC_SHA256
# Compilers and the development headers the call stack and the GPUI crates probe at build time (the list is the
# one of upstream's own Linux CI: clang, mold, glib, fontconfig, alsa, pulse, va, xkbcommon, X11, wayland,
# pipewire), libsqlite3 (the backend's mirror and history databases link the system library, which desktop-base
# provides at run time: the smoke test checks with ldd), plus git/unzip/brotli for this recipe, cmake/make/gcc for aws-lc and sqlite, llvm for llvm-ar (the
# wasm32 build of sqlite) and python3 for the licence listing.
RUN --mount=type=bind,source=scripts,target=/scripts \
    . /scripts/apt-snapshot.sh; \
    export APT_SNAPSHOT="${BUILD_APT_SNAPSHOT}"; \
    malrunar_snapshot_enable; \
    malrunar_retry malrunar_apt install -y --no-install-recommends \
        git unzip xz-utils brotli python3 pkg-config cmake make gcc g++ perl \
        clang llvm mold libclang-dev \
        libglib2.0-dev libfontconfig-dev libasound2-dev libpulse-dev libva-dev \
        libxkbcommon-dev libxkbcommon-x11-dev libx11-dev libxcb1-dev libxext-dev libxfixes-dev \
        libxdamage-dev libxrandr-dev libxcomposite-dev libwayland-dev libpipewire-0.3-dev libsqlite3-dev; \
    malrunar_snapshot_disable
# Rust from the official installers (no rustup, no network at build time after this layer), the wasm32 standard
# library, wasm-bindgen's command line tool, and the WebRTC library the call engine links.
RUN --mount=type=bind,from=downloads,source=/,target=/downloads \
    echo "${RUST_SHA256}  /downloads/rust.tar.xz" | sha256sum -c -; \
    echo "${RUST_STD_WASM32_SHA256}  /downloads/rust-std-wasm32.tar.xz" | sha256sum -c -; \
    echo "${WASM_BINDGEN_SHA256}  /downloads/wasm-bindgen.tar.gz" | sha256sum -c -; \
    echo "${LIBWEBRTC_SHA256}  /downloads/libwebrtc.zip" | sha256sum -c -; \
    mkdir /tmp/rust /tmp/rust-std; \
    tar -xJf /downloads/rust.tar.xz --strip-components=1 -C /tmp/rust; \
    /tmp/rust/install.sh --prefix=/opt/rust --components=rustc,cargo,rust-std-x86_64-unknown-linux-gnu --disable-ldconfig >/dev/null; \
    tar -xJf /downloads/rust-std-wasm32.tar.xz --strip-components=1 -C /tmp/rust-std; \
    /tmp/rust-std/install.sh --prefix=/opt/rust --components=rust-std-wasm32-unknown-unknown --disable-ldconfig >/dev/null; \
    rm -rf /tmp/rust /tmp/rust-std; \
    mkdir -p /opt/wasm-bindgen; \
    tar -xzf /downloads/wasm-bindgen.tar.gz --strip-components=1 -C /opt/wasm-bindgen; \
    mkdir -p /opt/libwebrtc; \
    unzip -q /downloads/libwebrtc.zip -d /opt/libwebrtc; \
    test -d /opt/libwebrtc/linux-x64-release; \
    test -r /opt/libwebrtc/linux-x64-release/LICENSE.md; \
    ls /opt/wasm-bindgen
ENV PATH=/opt/rust/bin:/opt/wasm-bindgen:$PATH \
    CARGO_HOME=/cargo \
    CARGO_NET_RETRY=10 \
    CARGO_TERM_COLOR=never \
    CARGO_PROFILE_RELEASE_DEBUG=0 \
    CC=clang \
    CXX=clang++ \
    CC_wasm32_unknown_unknown=clang \
    AR_wasm32_unknown_unknown=llvm-ar \
    LK_CUSTOM_WEBRTC=/opt/libwebrtc/linux-x64-release

# Upstream at the pinned commit (fetched by commit id and asserted), the patches of the port on top of it.
FROM toolchain AS source
ARG RUSTY_TEAMS_COMMIT
ARG RUSTY_TEAMS_PORT_TREE
RUN git init -q /src; \
    cd /src; \
    git remote add origin https://github.com/danieldaeschle/rusty-teams.git; \
    n=1; until git fetch -q --depth 1 origin "${RUSTY_TEAMS_COMMIT}"; do [ "$n" -lt 5 ] || exit 1; sleep $((n * 10)); n=$((n + 1)); done; \
    git checkout -q --detach FETCH_HEAD; \
    test "$(git rev-parse HEAD)" = "${RUSTY_TEAMS_COMMIT}"
WORKDIR /src
# The patches apply in file name order and must leave exactly the tree pinned in pins.env.
RUN --mount=type=bind,source=patches,target=/patches \
    for patch in /patches/*.patch; do \
        echo "applying $(basename "$patch")"; \
        git apply --index --whitespace=nowarn "$patch"; \
    done; \
    test "$(git write-tree)" = "${RUSTY_TEAMS_PORT_TREE}"
# The one network use of the build: the crates of Cargo.lock (every platform's, so both builds run offline).
# libwebrtc is not among them: LK_CUSTOM_WEBRTC points the build script at the verified copy above.
ARG LIBWEBRTC_TAG
ARG WASM_BINDGEN_VERSION
RUN --mount=type=cache,target=/cargo/registry \
    --mount=type=cache,target=/cargo/git \
    grep -q "pub const WEBRTC_TAG: &str = \"${LIBWEBRTC_TAG}\";" vendor/webrtc-sys-build/src/lib.rs; \
    locked="$(awk '$0 == "name = \"wasm-bindgen\"" { getline; gsub(/[^0-9.]/, "", $3); print $3; exit }' Cargo.lock)"; \
    test "$locked" = "${WASM_BINDGEN_VERSION}"; \
    test "$(wasm-bindgen --version)" = "wasm-bindgen ${WASM_BINDGEN_VERSION}"; \
    cargo --version; rustc --version; clang --version | head -n 1; \
    cargo fetch --locked

# The browser bundle. Upstream's own script (crates/web-app/build.sh): `release-wasm` profile, wasm-bindgen, the
# page named by a hash of the module and its glue (`web_app.js?v=<hash>`, `web_app_bg.wasm?v=<hash>`), gzip
# and brotli copies of the module. The step asserts that the hash in index.html is the one of the files shipped
# and that both copies decompress to the shipped module. Its target directory is deleted at the end of the step: the native build below
# is a separate step so that two release builds are never on the disk (or running) at once.
FROM source AS web
RUN --mount=type=cache,target=/cargo/registry \
    --mount=type=cache,target=/cargo/git \
    --network=none \
    export CARGO_NET_OFFLINE=true; \
    crates/web-app/build.sh; \
    rm -rf target; \
    mkdir -p /out/opt/malrunar/rusty-teams; \
    cp -r crates/web-app/dist /out/opt/malrunar/rusty-teams/web; \
    rm -rf crates/web-app/dist; \
    find /out/opt/malrunar/rusty-teams/web -name '*.d.ts' -delete; \
    for f in index.html web_app.js web_app_bg.wasm web_app_bg.wasm.br web_app_bg.wasm.gz NotoColorEmoji.ttf; do \
        test -s "/out/opt/malrunar/rusty-teams/web/$f"; \
    done; \
    web=/out/opt/malrunar/rusty-teams/web; \
    if grep -q '__BUNDLE_V__' "$web/index.html"; then echo 'index.html still holds the version placeholder'; exit 1; fi; \
    version="$(cat "$web/web_app_bg.wasm" "$web/web_app.js" | sha256sum | cut -c1-12)"; \
    [ "$(grep -o "web_app.js?v=[0-9a-f]*" "$web/index.html" | sort -u)" = "web_app.js?v=$version" ]; \
    [ "$(grep -o "web_app_bg.wasm?v=[0-9a-f]*" "$web/index.html" | sort -u)" = "web_app_bg.wasm?v=$version" ]; \
    brotli -d -c "$web/web_app_bg.wasm.br" | cmp - "$web/web_app_bg.wasm"; \
    gzip -d -c "$web/web_app_bg.wasm.gz" | cmp - "$web/web_app_bg.wasm"; \
    echo "bundle version $version"; \
    ls -lR "$web"

# The native backend (headless, with the call engine), linked with the system's shared libraries.
FROM web AS backend
ARG LIBWEBRTC_TAG
ARG LIBWEBRTC_SHA256
RUN --mount=type=cache,target=/cargo/registry \
    --mount=type=cache,target=/cargo/git \
    --network=none \
    export CARGO_NET_OFFLINE=true; \
    cargo build --release --locked --offline -p web-backend; \
    install -D -m 755 target/release/web-backend /out/opt/malrunar/rusty-teams/bin/web-backend; \
    cargo test --release --locked --offline -p session --lib; \
    cargo test --release --locked --offline -p chatsvc --lib -- realtime::liveness::; \
    cargo test --release --locked --offline -p web-backend --no-default-features --lib -- shutdown:: msal_key_tests:: call_state mirror_tests::; \
    rm -rf target; \
    ls -l /out/opt/malrunar/rusty-teams/bin/web-backend

# Licences: upstream's, the WebRTC library's, those of the font, emoji, icon and model assets, and those of every
# Rust package in the two builds.
COPY scripts/rust-licenses.py /scripts/rust-licenses.py
RUN --mount=type=cache,target=/cargo/registry \
    --mount=type=cache,target=/cargo/git \
    --network=none \
    out=/out/opt/malrunar/rusty-teams; \
    mkdir -p "$out/licenses"; \
    cargo metadata --format-version 1 --locked --offline | python3 /scripts/rust-licenses.py web-backend web-app "$out"; \
    cp LICENSE "$out/licenses/rusty-teams-LICENSE"; \
    mkdir -p "$out/licenses/assets"; \
    find crates -path '*/assets/*' -type f \( -iname '*licen*' -o -iname '*OFL*' -o -name 'NotoColorEmoji.txt' \) -print0 \
        | while IFS= read -r -d '' f; do cp "$f" "$out/licenses/assets/$(printf '%s' "${f#crates/}" | tr '/' '_')"; done; \
    test -n "$(ls "$out/licenses/assets")"; \
    cp /opt/libwebrtc/linux-x64-release/LICENSE.md "$out/licenses/libwebrtc-LICENSE.md"; \
    commit="$(git rev-parse HEAD)"; \
    version="$(sed -n 's/^version = "\(.*\)"$/\1/p' Cargo.toml | head -n 1)"; \
    printf 'rusty-teams (upstream workspace version %s) built from https://github.com/danieldaeschle/rusty-teams at commit %s (MIT)\ncrates: Cargo.lock of that commit as patched, --locked\npatched at build time by the files in rusty-teams/patches/ of https://github.com/iarnvidr/malrunar (see README.md); the patched tree is git tree %s\n\nlibwebrtc: %s, linux-x64-release from https://github.com/livekit/rust-sdks, sha256 %s (BSD-3-Clause and the licences of its third-party code, see licenses/libwebrtc-LICENSE.md)\nrust: %s, wasm-bindgen: %s\n' \
        "$version" "$commit" "$(git write-tree)" "${LIBWEBRTC_TAG}" "${LIBWEBRTC_SHA256}" "$(rustc --version)" "$(wasm-bindgen --version)" > "$out/SOURCE.txt"; \
    cat "$out/SOURCE.txt"

FROM scratch AS component
COPY --link --from=backend /out/ /
COPY --link LICENSE README.md /opt/malrunar/rusty-teams/
COPY --link bin/ /opt/malrunar/rusty-teams/bin/
COPY --link lib/ /opt/malrunar/rusty-teams/lib/
COPY --link etc/ /etc/
