"""Resolve the pinned toolchain and the content-addressed sandbox image tag.

The verifier image bakes its Lean toolchain in at build time, so the image tag and
every actions/cache key must change whenever `lean-toolchain` does. This script
reads the repository's `lean-toolchain` (falling back to the manifest's
`[lean].toolchain`), hashes it, and derives `<image-repository>:<short-sha256>`
plus the build arguments used by the "Build verifier sandbox image" step.
"""

from __future__ import annotations

import hashlib
import os
import sys

from common import ROOT, emit, load_manifest, summary

HASH_LENGTH = 12
DEFAULT_IMAGE = "rosettalean/verifier:0.1.0"


def _toolchain_from_file() -> str:
    candidate = ROOT / "lean-toolchain"
    if candidate.is_file():
        return candidate.read_text(encoding="utf-8").strip()
    return ""


def image_repository(image: str) -> str:
    """Strip a trailing tag or digest from an image reference.

    Registry ports (e.g. localhost:5000/verifier) are not tags: a colon only
    introduces a tag when it appears after the last path separator.
    """
    reference = image.strip().split("@", 1)[0]
    if not reference:
        return reference
    slash = reference.rfind("/")
    colon = reference.rfind(":")
    if colon > slash:
        return reference[:colon]
    return reference


def main() -> int:
    configured = (os.environ.get("IMAGE") or "").strip()
    toolchain = _toolchain_from_file()
    source = "lean-toolchain"
    if not toolchain:
        try:
            manifest = load_manifest(required=False)
        except SystemExit as exc:
            print(f"::error::{exc}")
            return 1
        if manifest is None:
            print("::error::no lean-toolchain file and no rosettalean.toml to read the toolchain from")
            return 1
        toolchain = manifest.toolchain.strip()
        source = "rosettalean.toml"
        if not configured:
            configured = str(manifest.verifier_settings.get("docker_image") or DEFAULT_IMAGE)
    if not toolchain:
        print("::error::the pinned Lean toolchain resolves to an empty string")
        return 1
    if not configured:
        configured = DEFAULT_IMAGE

    digest = hashlib.sha256(toolchain.encode("utf-8")).hexdigest()[:HASH_LENGTH]
    repository = image_repository(configured)
    if not repository:
        print(f"::error::cannot derive an image repository from {configured!r}")
        return 1
    image = f"{repository}:{digest}"

    emit("toolchain", toolchain)
    emit("toolchain-source", source)
    emit("toolchain-hash", digest)
    emit("image-repository", repository)
    emit("image", image)
    summary(
        "### RosettaLean sandbox image\n\n"
        f"* toolchain: {toolchain} (source: {source})\n"
        f"* toolchain hash: {digest}\n"
        f"* image: {image}"
    )
    print(f"resolved sandbox image {image} from toolchain {toolchain!r} ({source})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
