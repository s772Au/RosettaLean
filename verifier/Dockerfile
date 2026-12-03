# Build:  docker build -f verifier/Dockerfile -t rosettalean/verifier:0.1.0 .
# Run:    docker run --rm --network=none -v "$PWD:/src:ro" rosettalean/verifier:0.1.0 theorems/x/y.lean
#
# The image contains elan + the pinned Lean toolchain + prebuilt RosettaLeanMeta.
# CI restores it from cache into the checkout, which is mounted read-only at /src
# and copied into a writable tmpfs by the entrypoint.
FROM ubuntu:24.04
ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG http_proxy
ARG https_proxy

ARG LEAN_TOOLCHAIN=leanprover/lean4:v4.36.0
ARG LEAN_TARBALL_URL=https://github.com/leanprover/lean4/releases/download/v4.36.0/lean-4.36.0-linux.tar.zst
ARG LEAN_TARBALL_SHA256=2b7ab1ed8b92d2e6abfaf41344823b510064dbc9c0260cac73eb496ab2dea6eb
ARG LEAN_TARBALL_URL_AARCH64=https://github.com/leanprover/lean4/releases/download/v4.36.0/lean-4.36.0-linux_aarch64.tar.zst
ARG LEAN_TARBALL_SHA256_AARCH64=35471998152191ef809418ce5bf61f8fc5f209e5e3be05b48bdc4949fdb3e726
# P1-5: pin the elan release and verify the installer hash; never execute an
# unverified curl | sh from the moving master branch.
ARG ELAN_VERSION=v4.5.0
ARG ELAN_INIT_SHA256=a620ff1641616222c8d37c54845492004bb84d6877cdbc944dd65c1aa685bf53
ENV DEBIAN_FRONTEND=noninteractive
ENV ELAN_HOME=/opt/elan
ENV PATH=/opt/elan/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git build-essential python3 libgmp-dev libgmp10 zstd aria2 \
 && rm -rf /var/lib/apt/lists/*

RUN curl -sSfL "https://raw.githubusercontent.com/leanprover/elan/${ELAN_VERSION}/elan-init.sh" -o /tmp/elan-init.sh \
  && echo "${ELAN_INIT_SHA256}  /tmp/elan-init.sh" | sha256sum -c - \
  && sh /tmp/elan-init.sh -y --default-toolchain "$LEAN_TOOLCHAIN" \
  && rm /tmp/elan-init.sh \
  && mkdir -p /opt/elan/toolchains /tmp/lean-toolchain \
  && ARCH="$(uname -m)" \
  && if [ "$ARCH" = "aarch64" ]; then TARBALL_URL="${LEAN_TARBALL_URL_AARCH64}"; TARBALL_SHA="${LEAN_TARBALL_SHA256_AARCH64}"; else TARBALL_URL="${LEAN_TARBALL_URL}"; TARBALL_SHA="${LEAN_TARBALL_SHA256}"; fi \
  && aria2c -x 16 -s 16 -k 1M --file-allocation=none --console-log-level=warn \
       -d /tmp -o lean-toolchain.tar.zst "$TARBALL_URL" \
  && echo "$TARBALL_SHA  /tmp/lean-toolchain.tar.zst" | sha256sum -c - \
  && tar --zstd -xf /tmp/lean-toolchain.tar.zst -C /tmp/lean-toolchain --strip-components=1 \
  && TOOLCHAIN_DIR="$(printf '%s' "${LEAN_TOOLCHAIN}" | sed 's#/#--#g; s/:/---/g')" \
  && cp -a /tmp/lean-toolchain "/opt/elan/toolchains/$TOOLCHAIN_DIR" \
  && rm -rf /tmp/lean-toolchain /tmp/lean-toolchain.tar.zst \
  && "/opt/elan/toolchains/$TOOLCHAIN_DIR/bin/lean" --version \
  && chmod -R a+rX /opt/elan


# P1-B: bake RosettaLeanMeta into the image so a pure-Docker host (no host lake)
# can still run kernel-type audits and Proof-DAG extraction.
COPY lean_meta/ /opt/rosettalean_meta
RUN cd /opt/rosettalean_meta \
  && TOOLCHAIN_BIN="$(ls -d /opt/elan/toolchains/*/bin | head -n1)" \
  && PATH="$TOOLCHAIN_BIN:$PATH" lake build RosettaLeanMeta \
  && chmod -R a+rX /opt/rosettalean_meta

# ubuntu:24.04 already ships a UID 1000 account; only create one when missing.
RUN if ! getent passwd 1000 >/dev/null 2>&1; then useradd --create-home --uid 1000 rosetta; fi
COPY verifier/docker/entrypoint.py /usr/local/bin/rosettalean-entrypoint
RUN chmod 0555 /usr/local/bin/rosettalean-entrypoint

USER 1000:1000
WORKDIR /work
ENTRYPOINT ["/usr/local/bin/rosettalean-entrypoint"]
