r"""Drive the Lean 4 metaprogramming extractor from Python.

The Lean extractor is a library of commands (`#rosettalean_dag`,
`#rosettalean_tree`, `#rosettalean_type`) that must run inside the target
project's elaboration, because only there is the compiled Lean.Environment of the
imported modules available.

The driver never edits the target repository's `lakefile.toml`/`lake-manifest.json`
(red-team P1-03: patching them corrupts the project's manifest and can silently
change which Mathlib revision is used). Instead it:

1. builds the `RosettaLeanMeta` package **once** into a content-addressed cache
   directory (`~/.cache/rosettalean/lean_meta/<source+toolchain hash>/`);
2. runs the probe module with `lake env lean`, injecting the built library through
   `LEAN_PATH` (Lake appends inherited `LEAN_PATH` entries, so the target project's
   own Mathlib search path is preserved);
3. reads the JSON artifacts the commands write and removes every scratch file.

All paths handed to Lean are normalised to forward slashes: a Windows path such
as `C:\Users\x\dag.json` inside a Lean string literal would otherwise be parsed
as an escape sequence and break the probe (red-team P1-03, driver.py:217-219).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .dag import canonical_dag_hash, finalize_dag, utc_now, validate_dag
from .source_extract import (
    collect_declarations,
    extract_dag_from_source,
    extract_proof_tree_from_source,
    module_name_for as source_module_name,
)

LEAN_META_PACKAGE = Path(__file__).resolve().parents[1]
CACHE_ROOT = Path(
    os.environ.get("ROSETTALEAN_META_CACHE")
    or (Path.home() / ".cache" / "rosettalean" / "lean_meta")
)


class LeanMetaUnavailable(RuntimeError):
    """Raised when the Lean backend cannot be used."""


class LeanMetaError(RuntimeError):
    """Raised when the Lean backend runs but extraction fails."""


@dataclass
class ExtractionResult:
    dag: dict[str, Any]
    proof_tree: dict[str, Any] | None
    backend: str
    warnings: list[str] = field(default_factory=list)

    @property
    def dag_hash(self) -> str:
        return canonical_dag_hash(self.dag)


def lean_available() -> bool:
    return shutil.which("lake") is not None


def module_name_for(lean_file: str) -> str:
    path = lean_file.replace("\\", "/").strip("/")
    if not path.endswith(".lean"):
        raise ValueError(f"not a Lean file: {lean_file!r}")
    return path[: -len(".lean")].replace("/", ".")


def _lean_string(value: str) -> str:
    """Render a file system path as a safe Lean string literal body."""
    normalized = str(value).replace("\\", "/")
    return normalized.replace('"', '\\"')


def _package_fingerprint(package: Path, toolchain: str) -> str:
    digest = hashlib.sha256()
    digest.update(toolchain.encode("utf-8"))
    for path in sorted(package.rglob("*")):
        if path.is_dir() or ".lake" in path.parts:
            continue
        if path.suffix not in (".lean", ".toml", ".json", ".toolchain"):
            continue
        digest.update(path.relative_to(package).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def ensure_lean_meta(package: str | Path | None = None) -> Path:
    """Build (or reuse) RosettaLeanMeta and return its `LEAN_PATH` library dir."""
    package_path = Path(package).resolve() if package else LEAN_META_PACKAGE
    if not (package_path / "lakefile.toml").is_file():
        raise LeanMetaUnavailable(f"lean_meta package not found at {package_path}")
    if not lean_available():
        raise LeanMetaUnavailable(
            "lake is not installed; install the pinned Lean toolchain "
            "(elan toolchain install $(cat lean_meta/lean-toolchain)) or use the Docker sandbox"
        )
    toolchain = ""
    toolchain_file = package_path / "lean-toolchain"
    if toolchain_file.is_file():
        toolchain = toolchain_file.read_text(encoding="utf-8").strip()
    key = _package_fingerprint(package_path, toolchain)
    build_dir = CACHE_ROOT / key / "lean_meta"
    lib_dir = build_dir / ".lake" / "build" / "lib" / "lean"
    marker = lib_dir / "RosettaLeanMeta.olean"
    if marker.is_file():
        return lib_dir
    if build_dir.exists():
        shutil.rmtree(build_dir, ignore_errors=True)
    build_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        package_path,
        build_dir,
        ignore=shutil.ignore_patterns(".lake", ".git", "*.olean", "*.ilean", "*.c", "*.trace"),
    )
    env = _trusted_env()
    env.setdefault("LEAN_ABORT_ON_PANIC", "1")
    env["LEAN_NUM_THREADS"] = "1"
    try:
        process = subprocess.run(
            ["lake", "build"],
            cwd=str(build_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1800,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise LeanMetaError("timed out while building RosettaLeanMeta") from exc
    if process.returncode != 0 or not marker.is_file():
        raise LeanMetaError(
            "failed to build RosettaLeanMeta:\n" + (process.stderr[-4000:] or process.stdout[-4000:])
        )
    return lib_dir


def _trusted_env() -> dict[str, str]:
    """Environment for building the *trusted* RosettaLeanMeta package.

    Host-side Lean runs are only ever performed for trusted local development; the
    mandatory CI/action/worker path executes PR-head code inside DockerSandbox. The
    environment is still scrubbed so tokens or proxy settings never leak into Lean.
    """
    from rosettalean_verifier.sandbox import _clean_env

    return _clean_env()


def _run_lean_probe(
    root: Path,
    lean_source: str,
    *,
    timeout: float,
) -> tuple[int, str]:
    probe_name = f"RosettaLeanProbe_{hashlib.sha256(lean_source.encode('utf-8')).hexdigest()[:12]}.lean"
    probe_path = root / probe_name
    env = _trusted_env()
    env.setdefault("LEAN_ABORT_ON_PANIC", "1")
    env["LEAN_NUM_THREADS"] = "1"
    try:
        lib_dir = ensure_lean_meta()
        inherited = env.get("LEAN_PATH", "")
        env["LEAN_PATH"] = str(lib_dir) + ((os.pathsep + inherited) if inherited else "")
        probe_path.write_text(lean_source, encoding="utf-8")
        process = subprocess.run(
            ["lake", "env", "lean", probe_name],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
        output = (process.stdout or "") + "\n" + (process.stderr or "")
        return process.returncode, output
    except subprocess.TimeoutExpired as exc:
        raise LeanMetaError(f"Lean probe timed out after {timeout:g}s") from exc
    finally:
        probe_path.unlink(missing_ok=True)


def _normalize_lean_dag(
    dag: dict[str, Any],
    *,
    root: Path,
    lean_file: str,
    lean_name: str,
    theorems_root: str,
) -> dict[str, Any]:
    """Enrich the Lean-emitted DAG with source-derived metadata and graph metrics."""
    from rosettalean_verifier.signature import parse_declarations

    source_path = root / lean_file
    source = source_path.read_text(encoding="utf-8") if source_path.is_file() else ""
    declarations = {decl.name: decl for decl in parse_declarations(source, include_defs=True)}
    target = declarations.get(lean_name)
    if target is not None:
        dag["target"]["statement"] = target.signature_text
        dag["target"]["statement_hash"] = "sha256:" + hashlib.sha256(
            target.signature_text.encode("utf-8")
        ).hexdigest()
    dag["target"]["source_file"] = lean_file
    toolchain_file = root / "lean-toolchain"
    if toolchain_file.is_file():
        dag["generator"]["toolchain"] = toolchain_file.read_text(encoding="utf-8").strip()
    index = collect_declarations(root, theorems_root=theorems_root)
    for node in dag.get("nodes", []):
        local = index.get(str(node["id"]))
        if local is not None:
            node["module"] = local.module
        elif node.get("module") is None:
            node.setdefault("module", None)
    dag["generated_at"] = utc_now()
    local_names = [
        str(node["id"]) for node in dag.get("nodes", []) if node.get("layer") == "project"
    ]
    finalize_dag(dag, local_names=local_names)
    errors = validate_dag(dag)
    if errors:
        raise LeanMetaError("Lean extractor produced invalid DAG:\n" + "\n".join(errors))
    return dag


def extract_with_lean(
    *,
    project_root: str | Path,
    lean_file: str,
    lean_name: str,
    local_names: list[str],
    out_dir: str | Path | None = None,
    timeout: float = 900.0,
    module_name: str | None = None,
    lean_meta_dir: str | Path | None = None,
    keep_artifacts: bool = False,
    theorems_root: str = "theorems",
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Run the Lean extractor and return (dag, proof_tree)."""
    root = Path(project_root).resolve()
    if not (root / lean_file).is_file():
        raise LeanMetaError(f"target Lean file not found: {lean_file}")
    ensure_lean_meta(lean_meta_dir)

    module = module_name or module_name_for(lean_file)
    scratch = Path(out_dir).resolve() if out_dir else Path(tempfile.mkdtemp(prefix="rosettalean-meta-", dir=str(root)))
    scratch.mkdir(parents=True, exist_ok=True)
    dag_out = scratch / "dag.json"
    tree_out = scratch / "tree.json"
    local_names_file = scratch / "local_names.txt"
    local_names_file.write_text("\n".join(local_names) + "\n", encoding="utf-8")
    wrapper = f"""-- Generated by the RosettaLean driver. Do not commit.
import RosettaLeanMeta
import {module}
open RosettaLeanMeta

#rosettalean_dag "{_lean_string(lean_name)}" "{_lean_string(dag_out)}" "{_lean_string(local_names_file)}"
#rosettalean_tree "{_lean_string(lean_name)}" "{_lean_string(tree_out)}"
"""
    try:
        code, output = _run_lean_probe(root, wrapper, timeout=timeout)
        if code != 0 or not dag_out.is_file():
            raise LeanMetaError("Lean extractor failed:\n" + output[-4000:])
        dag = json.loads(dag_out.read_text(encoding="utf-8"))
        dag = _normalize_lean_dag(
            dag,
            root=root,
            lean_file=lean_file,
            lean_name=lean_name,
            theorems_root=theorems_root,
        )
        tree: dict[str, Any] | None = None
        if tree_out.is_file():
            try:
                tree = json.loads(tree_out.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                tree = None
        return dag, tree
    finally:
        if not keep_artifacts:
            shutil.rmtree(scratch, ignore_errors=True)


def kernel_type_signature(
    project_root: str | Path,
    lean_file: str,
    source_text: str,
    lean_name: str,
    *,
    timeout: float = 300.0,
) -> dict[str, Any] | None:
    """Return the canonical elaborated `ConstantInfo.type` of *lean_name*.

    The source text is compiled from a scratch probe at the repository root, so
    both the base revision (read from git) and the head revision can be audited
    without touching the working tree. Returns None when the declaration does not
    exist in the elaborated environment.
    """
    root = Path(project_root).resolve()
    ensure_lean_meta()
    digest = hashlib.sha256((str(lean_file) + lean_name + source_text).encode("utf-8")).hexdigest()[:12]
    out_path = root / f"RosettaLeanType_{digest}.json"
    probe = (
        "import RosettaLeanMeta\n"
        + source_text.rstrip("\n")
        + "\n\n"
        + f'#rosettalean_type "{_lean_string(lean_name)}" "{_lean_string(out_path)}"\n'
    )
    try:
        code, output = _run_lean_probe(root, probe, timeout=timeout)
        if code != 0:
            raise LeanMetaError(f"kernel type extraction failed:\n{output[-4000:]}")
        if not out_path.is_file():
            return None
        payload = json.loads(out_path.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and "type" in payload:
            return payload["type"]
        return payload if isinstance(payload, dict) else None
    finally:
        out_path.unlink(missing_ok=True)


def extract_with_sandbox(
    sandbox,
    *,
    project_root: str | Path,
    lean_file: str,
    lean_name: str,
    local_names: list[str],
    meta_lib_dir: str | Path | None = None,
    timeout: float = 900.0,
    theorems_root: str = "theorems",
    deps_root: str | Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Extract the DAG and proof tree inside the Docker sandbox.

    PR-head Lean code is never executed on the host: the probe is written to the
    checkout but elaborated only inside the network-disabled container, with the
    prebuilt RosettaLeanMeta `.olean` library mounted read-only.
    """
    root = Path(project_root).resolve()
    source_path = root / lean_file
    if not source_path.is_file():
        raise LeanMetaError(f"target Lean file not found: {lean_file}")
    source = source_path.read_text(encoding="utf-8")
    extract_kwargs: dict[str, Any] = {
        "meta_lib_dir": meta_lib_dir,
        "timeout": timeout,
    }
    if deps_root is not None:
        extract_kwargs["deps_root"] = deps_root
    dag, tree = sandbox.extract_dag_tree(
        root,
        lean_file,
        source,
        lean_name,
        local_names,
        **extract_kwargs,
    )
    dag.setdefault("generator", {})["backend"] = "lean-meta-docker"
    dag = _normalize_lean_dag(dag, root=root, lean_file=lean_file, lean_name=lean_name, theorems_root=theorems_root)
    return dag, tree


def kernel_type_signature_with_sandbox(
    sandbox,
    *,
    project_root: str | Path,
    lean_file: str,
    source_text: str,
    lean_name: str,
    meta_lib_dir: str | Path | None = None,
    timeout: float = 300.0,
) -> dict[str, Any] | None:
    """Kernel elaborated type produced by a sandboxed `#rosettalean_type` probe."""
    return sandbox.kernel_type_signature(
        project_root,
        lean_file,
        source_text,
        lean_name,
        meta_lib_dir=meta_lib_dir,
        timeout=timeout,
    )


def extract_artifacts(
    *,
    root: str | Path,
    lean_file: str,
    lean_name: str,
    backend: str = "auto",
    theorems_root: str = "theorems",
    external_symbols: dict[str, dict[str, Any]] | None = None,
    toolchain: str = "",
    local_names: list[str] | None = None,
    timeout: float = 900.0,
    sandbox=None,
    meta_lib_dir: str | Path | None = None,
    deps_root: str | Path | None = None,
) -> ExtractionResult:
    """Extract a DAG (and proof tree when possible) honouring the backend request.

    When *sandbox* is a DockerSandbox, the Lean path runs entirely inside the
    container. Without a sandbox, only the source heuristic is used unless the
    explicit `lean` backend was requested (trusted local development).
    """
    root_path = Path(root)
    warnings: list[str] = []
    if backend not in ("auto", "lean", "source"):
        raise ValueError(f"unknown extractor backend {backend!r}")

    if backend in ("auto", "lean") and sandbox is not None:
        try:
            names = local_names
            if names is None:
                index = collect_declarations(root_path, theorems_root=theorems_root)
                names = sorted(key for key in index if not key.startswith("short:"))
            from rosettalean_verifier.sandbox import SandboxError, SandboxUnavailable

            if meta_lib_dir is None:
                try:
                    meta_lib_dir = ensure_lean_meta()
                except LeanMetaUnavailable as exc:
                    # Pure Docker deployments have no host lake: the image ships
                    # RosettaLeanMeta at /opt/rosettalean_meta, so extraction can
                    # still run entirely inside the container.
                    warnings.append(
                        f"host RosettaLeanMeta unavailable ({exc}); using the copy baked into the image"
                    )
            dag, tree = extract_with_sandbox(
                sandbox,
                project_root=root_path,
                lean_file=lean_file,
                lean_name=lean_name,
                local_names=names,
                meta_lib_dir=meta_lib_dir,
                timeout=timeout,
                theorems_root=theorems_root,
                deps_root=deps_root,
            )
            dag.setdefault("generator", {})["backend"] = "lean-meta-docker"
            return ExtractionResult(dag=dag, proof_tree=tree, backend="lean-meta-docker", warnings=warnings)
        except (SandboxError, SandboxUnavailable, LeanMetaUnavailable, LeanMetaError) as exc:
            if backend == "lean":
                raise
            warnings.append(f"in-sandbox Lean extraction unavailable, falling back to source heuristic: {exc}")
    elif backend in ("auto", "lean"):
        try:
            names = local_names
            if names is None:
                index = collect_declarations(root_path, theorems_root=theorems_root)
                names = sorted(key for key in index if not key.startswith("short:"))
            dag, tree = extract_with_lean(
                project_root=root_path,
                lean_file=lean_file,
                lean_name=lean_name,
                local_names=names,
                timeout=timeout,
                theorems_root=theorems_root,
            )
            return ExtractionResult(dag=dag, proof_tree=tree, backend="lean-meta", warnings=warnings)
        except (LeanMetaUnavailable, LeanMetaError) as exc:
            if backend == "lean":
                raise
            warnings.append(f"Lean backend unavailable, falling back to source heuristic: {exc}")

    dag = extract_dag_from_source(
        root=root_path,
        lean_file=lean_file,
        lean_name=lean_name,
        theorems_root=theorems_root,
        external_symbols=external_symbols,
        toolchain=toolchain,
    )
    tree = extract_proof_tree_from_source((root_path / lean_file).read_text(encoding="utf-8"), lean_name)
    return ExtractionResult(dag=dag, proof_tree=tree, backend="source-heuristic", warnings=warnings)


__all__ = [
    "CACHE_ROOT",
    "ExtractionResult",
    "LeanMetaError",
    "LeanMetaUnavailable",
    "ensure_lean_meta",
    "extract_artifacts",
    "extract_with_lean",
    "extract_with_sandbox",
    "kernel_type_signature",
    "kernel_type_signature_with_sandbox",
    "lean_available",
    "module_name_for",
]
