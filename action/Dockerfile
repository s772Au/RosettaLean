# RosettaLean container action (composite action fallback).
#
# The container variant runs the *static* admission stages (path policy, token
# preflight, statement pinning, pair conformance), the Proof-DAG / attribution
# preview and the combined report. Kernel compilation still belongs to
# verifier/Dockerfile: mount the verifier image through `sandbox: docker` in the
# composite action when a network-denied kernel check is required.
#
# Build from the repository root, because the Python packages live in sibling
# directories of action/:
#
#   docker build -f action/Dockerfile -t rosettalean/action:0.1.0 .
#   docker run --rm \
#     -e GITHUB_WORKSPACE=/github/workspace \
#     -e GITHUB_REPOSITORY=owner/repo \
#     -v "$PWD:/github/workspace" \
#     rosettalean/action:0.1.0
FROM python:3.12-slim

ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG http_proxy
ARG https_proxy

LABEL org.opencontainers.image.title="RosettaLean Action"
LABEL org.opencontainers.image.description="Static admission, Proof-DAG attribution and reporting for RosettaLean repositories"
LABEL org.opencontainers.image.licenses="Apache-2.0"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    REPORT_DIR=/github/workspace/.rosettalean/reports

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/rosettalean

# The package metadata plus every source tree the action scripts import. The
# translator is installed too: `pip install .` maps all four package trees, and
# keeping them present makes the wheel layout identical to a pip release.
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY verifier/ ./verifier/
COPY translator/ ./translator/
COPY worker/ ./worker/
COPY lean_meta/ ./lean_meta/
RUN python -m pip install --no-cache-dir --upgrade pip \
 && python -m pip install --no-cache-dir .

COPY action/scripts/ /opt/rosettalean/action/scripts/
COPY action/entrypoint.sh /usr/local/bin/rosettalean-action-entrypoint
RUN chmod 0555 /usr/local/bin/rosettalean-action-entrypoint \
 && mkdir -p /github/workspace

WORKDIR /github/workspace
ENTRYPOINT ["/usr/local/bin/rosettalean-action-entrypoint"]
