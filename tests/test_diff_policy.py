"""Unified-diff parsing and protected-path policy."""

from __future__ import annotations

from rosettalean_verifier.diff import (
    changed_lean_files,
    changed_pairs,
    parse_diff,
    protected_file_violations,
)

PROTECTED = [
    ".github/**",
    "lakefile.toml",
    "lakefile.lean",
    "lean-toolchain",
    "rosettalean.toml",
    "scripts/**",
]

MODIFY = """diff --git a/{path} b/{path}
index 1111111..2222222 100644
--- a/{path}
+++ b/{path}
@@ -1,2 +1,3 @@
 line one
+line two
 line three
"""


def modify(path: str) -> str:
    return MODIFY.format(path=path)


def test_parse_diff_extracts_paths_and_line_numbers() -> None:
    patch = (
        "diff --git a/x.lean b/x.lean\n"
        "--- a/x.lean\n"
        "+++ b/x.lean\n"
        "@@ -1,3 +1,4 @@\n"
        " keep\n"
        "-old\n"
        "+new1\n"
        "+new2\n"
        " keep2\n"
    )
    patches = parse_diff(patch)
    assert len(patches) == 1
    file_patch = patches[0]
    assert file_patch.old_path == "x.lean"
    assert file_patch.new_path == "x.lean"
    assert [line for line, _ in file_patch.added_lines] == [2, 3]
    assert [line for line, _ in file_patch.removed_lines] == [2]


def test_parse_diff_handles_new_files() -> None:
    patch = (
        "diff --git a/new.lean b/new.lean\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        "+++ b/new.lean\n"
        "@@ -0,0 +1,2 @@\n"
        "+theorem x : True := trivial\n"
        "+def y : Nat := 1\n"
    )
    file_patch = parse_diff(patch)[0]
    assert file_patch.status == "added"
    assert file_patch.old_path is None
    assert file_patch.new_path == "new.lean"


def test_parse_diff_detects_deletion() -> None:
    patch = (
        "diff --git a/gone.lean b/gone.lean\n"
        "deleted file mode 100644\n"
        "--- a/gone.lean\n"
        "+++ /dev/null\n"
        "@@ -1,1 +0,0 @@\n"
        "-theorem x : True := trivial\n"
    )
    file_patch = parse_diff(patch)[0]
    assert file_patch.status == "deleted"
    assert file_patch.new_path is None


def test_parse_diff_detects_rename_with_both_paths() -> None:
    patch = (
        "diff --git a/.github/workflows/ci.yml b/docs/ci-copy.yml\n"
        "similarity index 100%\n"
        "rename from .github/workflows/ci.yml\n"
        "rename to docs/ci-copy.yml\n"
    )
    file_patch = parse_diff(patch)[0]
    assert file_patch.status == "renamed"
    assert file_patch.old_path == ".github/workflows/ci.yml"
    assert file_patch.new_path == "docs/ci-copy.yml"


def test_parse_diff_handles_quoted_paths_with_spaces() -> None:
    patch = (
        'diff --git "a/theorems/my domain/a b.lean" "b/theorems/my domain/a b.lean"\n'
        '--- "a/theorems/my domain/a b.lean"\n'
        '+++ "b/theorems/my domain/a b.lean"\n'
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )
    file_patch = parse_diff(patch)[0]
    assert file_patch.new_path == "theorems/my domain/a b.lean"


def test_binary_patch_is_marked() -> None:
    patch = "diff --git a/x.lean b/x.lean\nBinary files a/x.lean and b/x.lean differ\n"
    file_patch = parse_diff(patch)[0]
    assert file_patch.binary is True


def test_protected_file_edit_is_rejected() -> None:
    violations = protected_file_violations(parse_diff(modify(".github/workflows/ci.yml")), PROTECTED)
    assert [violation.rule for violation in violations] == ["protected_file"]


def test_protected_root_files_are_rejected() -> None:
    for path in ("lakefile.toml", "lakefile.lean", "lean-toolchain", "rosettalean.toml"):
        violations = protected_file_violations(parse_diff(modify(path)), PROTECTED)
        assert [violation.rule for violation in violations] == ["protected_file"], path


def test_protected_subtree_glob_is_rejected() -> None:
    violations = protected_file_violations(parse_diff(modify("scripts/release.sh")), PROTECTED)
    assert [violation.rule for violation in violations] == ["protected_file"]


def test_rename_away_from_protected_path_is_rejected() -> None:
    patch = (
        "diff --git a/.github/workflows/ci.yml b/docs/harmless.md\n"
        "similarity index 100%\n"
        "rename from .github/workflows/ci.yml\n"
        "rename to docs/harmless.md\n"
    )
    violations = protected_file_violations(parse_diff(patch), PROTECTED)
    assert any(violation.rule == "protected_file" for violation in violations)


def test_protected_file_deletion_is_rejected() -> None:
    patch = (
        "diff --git a/lean-toolchain b/lean-toolchain\n"
        "deleted file mode 100644\n"
        "--- a/lean-toolchain\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-leanprover/lean4:v4.19.0\n"
    )
    violations = protected_file_violations(parse_diff(patch), PROTECTED)
    assert [violation.rule for violation in violations] == ["protected_file"]


def test_maintainer_is_allowed_to_touch_protected_files() -> None:
    violations = protected_file_violations(
        parse_diff(modify(".github/workflows/ci.yml")), PROTECTED, author_is_maintainer=True
    )
    assert violations == []


def test_theorems_tree_is_not_protected() -> None:
    violations = protected_file_violations(parse_diff(modify("theorems/number_theory/x.lean")), PROTECTED)
    assert violations == []


def test_path_traversal_is_rejected() -> None:
    patch = (
        "diff --git a/../evil.lean b/../evil.lean\n"
        "--- a/../evil.lean\n"
        "+++ b/../evil.lean\n"
        "@@ -1 +1 @@\n"
        "-a\n"
        "+b\n"
    )
    violations = protected_file_violations(parse_diff(patch), PROTECTED)
    assert "path_traversal" in {violation.rule for violation in violations}


def test_case_insensitive_protected_match() -> None:
    violations = protected_file_violations(parse_diff(modify(".GITHUB/workflows/ci.yml")), PROTECTED)
    assert [violation.rule for violation in violations] == ["protected_file"]


def test_changed_pair_helpers() -> None:
    patches = parse_diff(modify("theorems/number_theory/a.lean") + modify("theorems/number_theory/a.md"))
    lean_files, docs = changed_pairs(patches)
    assert lean_files == ["theorems/number_theory/a.lean"]
    assert docs == ["theorems/number_theory/a.md"]
    assert [patch.display_path for patch in changed_lean_files(patches)] == ["theorems/number_theory/a.lean"]
