# Build:  docker build -t rosettalean/verifier:0.1.0 verifier/
# Run:    docker run --rm --network=none -v "$PWD:/src:ro" rosettalean/verifier:0.1.0 theorems/x/y.lean
#
# The image contains elan + the pinned Lean toolchain. Mathlib is *not* baked in:
# CI restores it from cache into the checkout, which is mounted read-only at /src
# and copied into a writable tmpfs by the entrypoint.
FROM ubuntu:24.04

ARG LEAN_TOOLCHAIN=leanprover/lean4:v4.19.0
ENV DEBIAN_FRONTEND=noninteractive
ENV ELAN_HOME=/opt/elan
ENV PATH=/opt/elan/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git build-essential python3 libgmp-dev libgmp10 \
 && rm -rf /var/lib/apt/lists/*

RUN curl -sSfL https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh -o /tmp/elan-init.sh \
 && sh /tmp/elan-init.sh -y --default-toolchain "$LEAN_TOOLCHAIN" \
 && rm /tmp/elan-init.sh \
 && chmod -R a+rX /opt/elan

RUN useradd --create-home --uid 1000 rosetta
COPY docker/entrypoint.py /usr/local/bin/rosettalean-entrypoint
RUN chmod 0555 /usr/local/bin/rosettalean-entrypoint

USER 1000:1000
WORKDIR /work
ENTRYPOINT ["/usr/local/bin/rosettalean-entrypoint"]
