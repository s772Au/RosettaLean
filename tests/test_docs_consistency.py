"""Documentation/implementation consistency.

The protocol documents are the interface independent implementers rely on, so a
documentation claim that the code contradicts is a defect, not cosmetics. These
tests fail when a published document drifts away from the implementation:

* a repository path quoted in a document no longer exists;
* a documented CLI command/subcommand/flag does not exist;
* the published test count differs from what pytest actually collects;
* the action interface (inputs, outputs, modes, step ids, scripts) drifts from
  `spec/README.md` and `action/action.yml`;
* a Dockerfile documented in a README is missing;
* a test module is absent from the `tests/README.md` coverage map.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

REPO_DIRS = (
    "action",
    "verifier",
    "translator",
    "worker",
    "lean_meta",
    "spec",
    "tests",
    ".github",
)

PATH_REF = re.compile(
    r"(?<![\w/.-])((?:action|verifier|translator|worker|lean_meta|spec|tests|\.github)/[A-Za-z0-9_./-]+)"
)
CLI_LINE = re.compile(r"^\s*(rosettalean(?:-[a-z]+)?)\s+(.*)$")
CLI_MODULES = {
    "rosettalean-verify": "rosettalean_verifier.cli",
    "rosettalean-meta": "rosettalean_meta.cli",
    "rosettalean-cli": "rosettalean_worker.cli",
    "rosettalean": "rosettalean_worker.cli",
    "rosettalean-translate": "rosettalean_translator.cli",
}


def _doc_files() -> list[Path]:
    files = []
    for path in ROOT.rglob("*.md"):
        text = str(path).replace("\\", "/")
        if any(part in text for part in ("/__pycache__/", "/.git/", "/.pytest_cache/", "/node_modules/")):
            continue
        files.append(path)
    return sorted(files)


def _doc_code_blocks(text: str) -> list[str]:
    blocks = re.findall(r"```[a-zA-Z0-9_-]*\n(.*?)```", text, re.S)
    return blocks


def _parser_for(module_name: str) -> argparse.ArgumentParser:
    module = __import__(module_name, fromlist=["build_parser"])
    return module.build_parser()


def _subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _option_strings(parser: argparse.ArgumentParser) -> set[str]:
    found: set[str] = set()
    for action in parser._actions:
        found.update(action.option_strings)
    return found


def test_every_documented_repository_path_exists() -> None:
    missing: list[str] = []
    for doc in _doc_files():
        text = doc.read_text(encoding="utf-8", errors="replace")
        for match in PATH_REF.finditer(text):
            ref = match.group(1).rstrip(".,;:)`'\"")
            if not ref or ref.endswith("/"):
                continue
            candidate = ROOT / ref
            if candidate.exists():
                continue
            # "spec/schemas" and friends are directory references without a suffix.
            if (ROOT / ref.split("/")[0]).is_dir() and "." not in ref.rsplit("/", 1)[-1]:
                continue
            missing.append(f"{doc.relative_to(ROOT).as_posix()}: {ref}")
    assert not missing, "documents reference missing repository paths:\n  " + "\n  ".join(sorted(set(missing)))


def test_documented_cli_commands_exist() -> None:
    problems: list[str] = []
    checked = 0
    for doc in _doc_files():
        text = doc.read_text(encoding="utf-8", errors="replace")
        for block in _doc_code_blocks(text):
            for line in block.splitlines():
                match = CLI_LINE.match(line)
                if not match:
                    continue
                if line.rstrip().endswith("\\"):
                    continue  # multi-line invocation: the next line owns the flags
                binary, rest = match.group(1), match.group(2)
                module_name = CLI_MODULES.get(binary)
                if module_name is None:
                    problems.append(f"{doc.name}: unknown binary {binary!r}")
                    continue
                tokens = rest.split()
                sub = None
                flags: list[str] = []
                for token in tokens:
                    if token.startswith("-"):
                        flags.append(token.split("=")[0])
                    elif sub is None:
                        sub = token
                parser = _parser_for(module_name)
                if sub is None:
                    known = set(_option_strings(parser))
                    for flag in flags:
                        if flag not in known:
                            problems.append(f"{doc.name}: {binary} {flag} does not exist")
                    checked += 1
                    continue
                subs = _subparsers(parser)
                if sub not in subs:
                    problems.append(f"{doc.name}: {binary} has no subcommand {sub!r}")
                    continue
                known = set(_option_strings(parser)) | set(_option_strings(subs[sub]))
                for flag in flags:
                    if flag not in known:
                        problems.append(f"{doc.name}: {binary} {sub} {flag} does not exist")
                checked += 1
    assert checked >= 15, f"only {checked} documented CLI invocations were checked; the parser found too few"
    assert not problems, "documented CLI surface drifted:\n  " + "\n  ".join(sorted(set(problems)))


def test_published_test_counts_match_reality(request) -> None:
    """The count is published in README.md and tests/README.md; keep it honest.

    The session item list is the authoritative collection count, so no recursive
    `pytest --collect-only` subprocess is needed. Runs over a filtered subset
    (`-k`, a single file, ...) cannot know the repository-wide total and skip.
    """
    collected = len(request.session.items)
    config = request.config
    targets = {Path(str(arg)).resolve() for arg in config.args}
    if (targets not in ({ROOT}, {ROOT / "tests"}) or config.option.keyword
            or config.option.markexpr or config.getoption("lf", False) or config.getoption("deselect")
            or config.getoption("ignore") or config.getoption("ignore_glob")):
        pytest.skip("filtered subset run; the repository-wide count is unavailable")
    claimed: dict[str, list[int]] = {}
    for name in ("README.md", "tests/README.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        numbers = [int(value) for value in re.findall(r"(\d+)\s+tests?\b", text)]
        if numbers:
            claimed[name] = numbers
    assert claimed, "no document states a test count; keep at least one published count"
    for name, numbers in claimed.items():
        for value in numbers:
            assert value == collected, (
                f"{name} claims {value} tests but pytest collects {collected}; "
                "update the document (the count is enforced by tests/test_docs_consistency.py)"
            )


def test_tests_readme_covers_every_test_module() -> None:
    readme = (ROOT / "tests" / "README.md").read_text(encoding="utf-8")
    missing = [
        path.name
        for path in sorted((ROOT / "tests").glob("test_*.py"))
        if path.name not in readme
    ]
    assert not missing, "tests/README.md coverage map omits: " + ", ".join(missing)


def test_action_interface_matches_the_frozen_contract() -> None:
    yaml = pytest.importorskip("yaml")
    action = yaml.safe_load((ROOT / "action" / "action.yml").read_text(encoding="utf-8"))
    inputs = action["inputs"]
    outputs = action["outputs"]
    runs = action["runs"]
    assert runs["using"] == "composite"

    for name in ("mode", "sandbox", "allow-local", "config", "token", "report-dir"):
        assert name in inputs, f"action input {name!r} is missing"
    assert inputs["sandbox"]["default"] == "docker"
    assert inputs["allow-local"]["default"] == "false"
    assert inputs["mode"]["default"] == "verify"

    for name in ("verdict", "checked", "sorry-count", "changed-paths"):
        assert name in outputs, f"action output {name!r} is missing"

    # The four modes are frozen by spec/README.md section 4; the workflow, the
    # input validator and the summariser must agree on the same tuple.
    scripts_dir = ROOT / "action" / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import summarize  # noqa: E402  (action script, added to sys.path above)
    import validate_inputs  # noqa: E402

    frozen_modes = {"verify", "claim", "claim-gc", "attribution-sync"}
    assert set(validate_inputs.VALID_MODES) == frozen_modes
    assert set(summarize.VALID_MODES) == frozen_modes
    assert set(validate_inputs.VALID_SANDBOX_MODES) == {"docker", "auto", "local"}

    steps = runs["steps"]
    step_ids = {step.get("id") for step in steps if step.get("id")}
    for name, spec in outputs.items():
        reference = str(spec.get("value", ""))
        for step_id in re.findall(r"steps\.([A-Za-z0-9_-]+)\.outputs", reference):
            assert step_id in step_ids, f"output {name!r} references unknown step id {step_id!r}"

    scripts = set()
    for step in steps:
        run = step.get("run") or ""
        scripts.update(re.findall(r"\$ACTION_PATH/(scripts/[A-Za-z0-9_]+\.py)", run))
    for script in sorted(scripts):
        assert (ROOT / "action" / script).is_file(), f"action.yml runs missing script {script}"


def test_documented_dockerfiles_exist() -> None:
    missing: list[str] = []
    for doc in _doc_files():
        text = doc.read_text(encoding="utf-8", errors="replace")
        for match in re.finditer(r"-f\s+([A-Za-z0-9_./-]*Dockerfile)", text):
            candidate = ROOT / match.group(1)
            if not candidate.is_file():
                missing.append(f"{doc.relative_to(ROOT).as_posix()}: {match.group(1)}")
    assert not missing, "documents build a missing Dockerfile:\n  " + "\n  ".join(sorted(set(missing)))


def test_toolchain_pins_agree_everywhere() -> None:
    lean_toolchain = (ROOT / "lean_meta" / "lean-toolchain").read_text(encoding="utf-8").strip()
    example = (ROOT / "spec" / "rosettalean.example.toml").read_text(encoding="utf-8")
    match = re.search(r'toolchain\s*=\s*"([^"]+)"', example)
    assert match, "spec/rosettalean.example.toml does not pin a toolchain"
    assert match.group(1) == lean_toolchain
    dockerfile = (ROOT / "verifier" / "Dockerfile").read_text(encoding="utf-8")
    assert f"LEAN_TOOLCHAIN={lean_toolchain}" in dockerfile, "verifier/Dockerfile default toolchain drifted"
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert lean_toolchain in readme, "README does not state the pinned toolchain"


def test_package_scripts_are_importable() -> None:
    import tomllib

    with (ROOT / "pyproject.toml").open("rb") as handle:
        project = tomllib.load(handle)["project"]["scripts"]
    import importlib

    for name, target in project.items():
        module_name, _, attribute = target.partition(":")
        module = importlib.import_module(module_name)
        assert callable(getattr(module, attribute, None)), f"{name} points at a missing callable {target}"
