# syntax=docker/dockerfile:1
# StreamRec's isolated engagement broker. Build context must be signer/.
# The provider SDK is deliberately not fetched or copied into either stage.
FROM rust:1.97.1-bookworm@sha256:0e2bcaef56d041a486784e54104a81aebe0da44bd03019bd70bc0401e42e4a97 AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake pkg-config clang libclang-dev python3 \
    && apt-get clean

# The official Rust image may use the minimal rustup profile. Provision the
# formatter explicitly before the network-disabled test stage.
RUN rustup component add rustfmt --toolchain 1.97.1

WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY crates ./crates
COPY scripts/bench/counting_allocator.rs ./scripts/bench/counting_allocator.rs
COPY scripts/collect_registry_notices.py ./scripts/collect_registry_notices.py
COPY THIRD_PARTY_NOTICES.md LICENSE ./
# Registry dependencies are resolved against the committed lockfile; the
# subsequent compilation cannot access any network, including the provider.
RUN cargo fetch --locked
RUN --network=none cargo build --locked --offline --release -p ttl-live-api --bin ttl-live-api
RUN --network=none python3 scripts/collect_registry_notices.py --output /src/registry-notices


# The runtime carries the broker, trust roots, healthcheck client and notices.
FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e AS runtime

# Debian 12 security fixes verified against the public security index. Keep
# this runtime-specific, separate from the compiler environment above.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
    && apt-get install -y --no-install-recommends --only-upgrade \
        libzstd1 libpam-modules-bin libpam-modules libpam-runtime libpam0g zlib1g \
    && for spec in libzstd1=1.5.4+dfsg2-5+deb12u1 \
        libpam-modules-bin=1.5.2-6+deb12u3 libpam-modules=1.5.2-6+deb12u3 \
        libpam-runtime=1.5.2-6+deb12u3 libpam0g=1.5.2-6+deb12u3 \
        zlib1g=1:1.2.13.dfsg-1+deb12u1; do \
        installed="$(dpkg-query -W -f='${Version}' "${spec%%=*}")" \
        && dpkg --compare-versions "$installed" ge "${spec#*=}" || exit 1; \
    done \
    && apt-get clean

COPY --from=builder /src/target/release/ttl-live-api /usr/local/bin/ttl-live-api
COPY --from=builder /src/THIRD_PARTY_NOTICES.md /usr/share/doc/ttl-live-api/THIRD_PARTY_NOTICES.md
COPY --from=builder /src/LICENSE /usr/share/doc/ttl-live-api/LICENSE.MIT
COPY --from=builder /src/crates/ttl-live-proto/LICENSE.upstream /usr/share/doc/ttl-live-api/LICENSE.protobuf
COPY --from=builder /src/registry-notices /usr/share/doc/ttl-live-api/registry-notices

ENV TTL_BUNDLE=/signer/webmssdk.js \
    HOME=/tmp \
    XDG_CONFIG_HOME=/tmp \
    TTL_SESSION_FILE=/tmp/no-session

USER 999:999
# Match the broker's graceful shutdown handler. Compose supplies the explicit
# runtime command, isolated network, keys, read-only bundle and durable state.
STOPSIGNAL SIGINT
ENTRYPOINT ["/usr/local/bin/ttl-live-api"]
# A bare image invocation never starts a broker or attempts guest bootstrap.
CMD ["--help"]
