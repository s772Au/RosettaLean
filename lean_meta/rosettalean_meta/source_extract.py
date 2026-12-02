"""Offline (source-heuristic) Proof DAG and proof-structure extraction.

This is the fallback backend used when no Lean toolchain is available. It is
honest about what it can and cannot see:

* **Can** parse declarations, namespace scopes, signatures and bodies; resolve
  references to in-repository declarations exactly (qualified-name match);
* **Cannot** see through elaboration: implicit arguments, typeclass instances,
  macro expansions and same-named overloads are invisible. External references
  are therefore recognised only when they look like qualified global names
  (`Mathlib.Nat.Prime` style) or appear in a supplied symbol table.

Every artifact produced here is labelled `"backend": "source-heuristic"` and the
verifier refuses to treat heuristic layers as kernel-proof evidence.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from rosettalean_verifier.signature import Declaration, parse_declarations
from rosettalean_verifier.tokenize import Token, code_tokens, tokenize

from .dag import TOOL_VERSION, build_dag, utc_now

# Lean keywords, tactics and built-ins that must never become dependency edges.
NOISE = frozenset(
    """
    by at from show have let fun match with do if then else return pure bind
    theorem lemma def example structure class instance inductive namespace section end
    open variable universe noncomputable private protected partial unsafe mutual
    Type Prop Sort Sortu Nat Int Float String Char Bool List Option Array
    rfl trivial simp simpa rw rewrite exact apply intro intros refine obtain constructor
    induction cases rcases split use assumption exfalso contradiction done sorry
    sorryAx calc subst nth_rw conv unfold change clear rename revert generalize
    and or not iff exists forall true false where deriving attribute
    """.split()
)


def discover_repo_lean_files(root: str | Path, theorems_root: str = "theorems") -> list[Path]:
    base = Path(root) / theorems_root
    if not base.is_dir():
        base = Path(root)
    return sorted(base.rglob("*.lean"))


def module_name_for(lean_file: str | Path, root: str | Path) -> str:
    path = Path(lean_file)
    try:
        relative = path.resolve().relative_to(Path(root).resolve())
    except ValueError:
        relative = path
    return relative.with_suffix("").as_posix().replace("/", ".")


@dataclass
class LocalDeclaration:
    """A declaration plus the token spans needed for deps and blame ranges."""

    declaration: Declaration
    file: str
    module: str
    signature_tokens: list[Token] = field(default_factory=list)
    body_tokens: list[Token] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.declaration.name

    @property
    def short(self) -> str:
        return self.declaration.name.split(".")[-1]


def _tokens_for_file(source: str) -> list[Token]:
    return code_tokens(tokenize(source))


def _declaration_spans(tokens: list[Token], decls: list[Declaration]) -> list[tuple[int, int, int]]:
    """Return (signature_start_index, signature_end_index, body_end_index) per decl."""
    spans: list[tuple[int, int, int]] = []
    cursor = 0
    for decl in decls:
        short = decl.name.split(".")[-1]
        start_idx = cursor
        found = -1
        for idx in range(cursor, len(tokens)):
            tok = tokens[idx]
            if tok.line > decl.line and not (tok.line == decl.line):
                if tok.line > decl.end_line + 1:
                    break
            if tok.kind == "ident" and tok.value == decl.kind and tok.line <= decl.line:
                # the declaration keyword sits at decl.line
                for j in range(idx + 1, len(tokens)):
                    if tokens[j].kind != "ident":
                        continue
                    candidate = tokens[j].value.split(".")[-1]
                    if candidate == short and tokens[j].line <= decl.line + 1:
                        start_idx = j
                        found = j
                        break
                if found >= 0:
                    break
        if found < 0:
            start_idx = cursor
        sig_len = len(decl.signature_tokens)
        sig_end = start_idx + sig_len - 1
        if sig_end < start_idx:
            sig_end = start_idx
        body_end = sig_end
        while body_end + 1 < len(tokens) and tokens[body_end + 1].line <= decl.end_line:
            body_end += 1
        spans.append((start_idx, sig_end, body_end))
        cursor = body_end + 1
    return spans


def collect_declarations(
    root: str | Path,
    *,
    theorems_root: str = "theorems",
    lean_files: Iterable[str | Path] | None = None,
) -> dict[str, LocalDeclaration]:
    """Index all declarations of the repository by qualified name."""
    files = list(lean_files) if lean_files is not None else discover_repo_lean_files(root, theorems_root)
    index: dict[str, LocalDeclaration] = {}
    for raw in files:
        path = Path(raw)
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        tokens = _tokens_for_file(source)
        decls = parse_declarations(source, include_defs=True)
        spans = _declaration_spans(tokens, decls)
        module = module_name_for(path, root)
        relative = Path(path).as_posix()
        for decl, (start_idx, sig_end, body_end) in zip(decls, spans):
            local = LocalDeclaration(
                declaration=decl,
                file=relative,
                module=module,
                signature_tokens=tokens[start_idx : sig_end + 1],
                body_tokens=tokens[sig_end + 1 : body_end + 1],
            )
            index[decl.name] = local
            # also index short names when unambiguous (helps unqualified references)
            index.setdefault(f"short:{decl.name.split('.')[-1]}", local)
    return index


def _normalized_index(index: dict[str, LocalDeclaration]) -> tuple[dict[str, LocalDeclaration], dict[str, list[LocalDeclaration]]]:
    qualified: dict[str, LocalDeclaration] = {}
    by_short: dict[str, list[LocalDeclaration]] = {}
    for key, local in index.items():
        if key.startswith("short:"):
            by_short.setdefault(key[len("short:") :], []).append(local)
        else:
            qualified[key] = local
    return qualified, by_short


def _looks_like_global_name(token_value: str) -> bool:
    parts = token_value.split(".")
    if len(parts) < 2:
        return False
    head = parts[0]
    if not head or not head[0].isupper():
        return False
    return True


def _is_noise(token: Token) -> bool:
    if token.kind != "ident":
        return True
    value = token.value
    if value in NOISE:
        return True
    # binder/field access such as h.foo, x.1, f.g
    if "." in value and value.split(".")[0] and value.split(".")[0][0].islower():
        return True
    return False


def _resolve(
    token: Token,
    qualified: dict[str, LocalDeclaration],
    by_short: dict[str, list[LocalDeclaration]],
    external_symbols: dict[str, dict[str, Any]],
) -> tuple[str, str] | None:
    """Resolve a token to (node_id, layer) or None."""
    if _is_noise(token):
        return None
    value = token.value
    if value in qualified:
        return value, "project"
    short = value.split(".")[-1]
    candidates = by_short.get(short, [])
    # An unqualified reference resolves when the short name is unambiguous in the
    # repository (the common case for declarations inside the same namespace).
    if len(candidates) == 1:
        return candidates[0].name, "project"
    if value in external_symbols:
        return value, "infrastructure"
    if _looks_like_global_name(value):
        return value, "infrastructure"
    return None


def _dependency_edges(
    local: LocalDeclaration,
    qualified: dict[str, LocalDeclaration],
    by_short: dict[str, list[LocalDeclaration]],
    external_symbols: dict[str, dict[str, Any]],
) -> dict[str, str]:
    """Return {dep_id: kind} where kind is type/value/both."""
    kinds: dict[str, str] = {}
    for token in local.signature_tokens:
        resolved = _resolve(token, qualified, by_short, external_symbols)
        if resolved is None or resolved[0] == local.name:
            continue
        kinds[resolved[0]] = "type"
    for token in local.body_tokens:
        resolved = _resolve(token, qualified, by_short, external_symbols)
        if resolved is None or resolved[0] == local.name:
            continue
        kinds[resolved[0]] = "both" if kinds.get(resolved[0]) == "type" else "value"
    return kinds


def _node_from_local(
    local: LocalDeclaration,
    deps: dict[str, str],
    local_layer: set[str],
) -> dict[str, Any]:
    decl = local.declaration
    signature_size = len(local.signature_tokens)
    proof_size = len(local.body_tokens)
    kind_map = {
        "theorem": "theorem",
        "lemma": "theorem",
        "def": "definition",
        "abbrev": "definition",
        "inductive": "inductive",
        "structure": "inductive",
        "class": "inductive",
        "instance": "definition",
        "axiom": "axiom",
        "opaque": "opaque",
    }
    return {
        "id": local.name,
        "short": local.short,
        "kind": kind_map.get(decl.kind, "unknown"),
        "layer": "project" if local.name in local_layer else "infrastructure",
        "module": local.module,
        "declared_in_repo": True,
        "expr_size": signature_size + proof_size,
        "statement_size": signature_size,
        "proof_size": proof_size,
        "depth": 0,
        "fanout": 0,
        "is_root": False,
        "depends_on": sorted(deps),
    }


def _external_node(name: str, external_symbols: dict[str, dict[str, Any]]) -> dict[str, Any]:
    info = external_symbols.get(name, {})
    return {
        "id": name,
        "short": name.split(".")[-1],
        "kind": str(info.get("kind", "unknown")),
        "layer": "infrastructure",
        "module": info.get("module") or None,
        "declared_in_repo": False,
        "expr_size": int(info.get("expr_size", 0) or 0),
        "statement_size": int(info.get("statement_size", 0) or 0),
        "proof_size": int(info.get("proof_size", 0) or 0),
        "depth": 0,
        "fanout": 0,
        "is_root": False,
        "depends_on": [],
    }


def extract_dag_from_source(
    *,
    root: str | Path,
    lean_file: str,
    lean_name: str,
    theorems_root: str = "theorems",
    external_symbols: dict[str, dict[str, Any]] | None = None,
    toolchain: str = "",
    generated_at: str | None = None,
    max_nodes: int = 2000,
) -> dict[str, Any]:
    """Build a source-heuristic Proof DAG for one declaration."""
    root_path = Path(root)
    files = discover_repo_lean_files(root_path, theorems_root)
    all_declarations = collect_declarations(root_path, theorems_root=theorems_root, lean_files=files)
    qualified, by_short = _normalized_index(all_declarations)
    externals = dict(external_symbols or {})

    target_name = lean_name
    if target_name not in qualified:
        candidates = [name for name in qualified if name.endswith("." + lean_name) or name.split(".")[-1] == lean_name]
        if len(candidates) != 1:
            raise ValueError(
                f"cannot resolve target declaration {lean_name!r}; "
                f"candidates={candidates[:5]}"
            )
        target_name = candidates[0]

    local_layer: set[str] = set()
    edges: dict[str, dict[str, str]] = {}
    nodes_by_name: dict[str, dict[str, Any]] = {}
    queue = [target_name]
    ext_seen: set[str] = set()
    while queue:
        current = queue.pop(0)
        if current in nodes_by_name or len(nodes_by_name) > max_nodes:
            continue
        local = qualified.get(current)
        if local is None:
            continue
        deps = _dependency_edges(local, qualified, by_short, externals)
        nodes_by_name[current] = _node_from_local(local, deps, local_layer={current})
        local_layer.add(current)
        edges[current] = deps
        for dep in deps:
            if dep in qualified:
                if dep not in nodes_by_name:
                    queue.append(dep)
            elif dep not in ext_seen:
                ext_seen.add(dep)
                nodes_by_name[dep] = _external_node(dep, externals)

    target_local = qualified[target_name]
    target_node = nodes_by_name[target_name]
    target_node["kind"] = "theorem" if target_local.declaration.kind in ("theorem", "lemma") else "definition"
    target_node["layer"] = "project"
    target_node["is_root"] = True
    statement = target_local.declaration.signature_text

    # Layer assignments: everything discovered through local traversal is project.
    for name, node in nodes_by_name.items():
        node["layer"] = "project" if name in local_layer else "infrastructure"

    nodes = sorted(nodes_by_name.values(), key=lambda node: str(node["id"]))
    dag = build_dag(
        target_name=target_name,
        target_kind=target_node["kind"],
        target_statement=statement,
        source_file=lean_file,
        nodes=nodes,
        backend="source-heuristic",
        toolchain=toolchain,
        local_names=sorted(local_layer),
        generated_at=generated_at,
    )
    # preserve edge kinds discovered during extraction
    edge_kinds = {}
    for source, deps in edges.items():
        for target, kind in deps.items():
            edge_kinds[(source, target)] = kind
    for edge in dag.get("edges", []):
        kind = edge_kinds.get((edge["from"], edge["to"]))
        if kind:
            edge["kind"] = kind
    return dag


def extract_proof_tree_from_source(source: str, lean_name: str, *, max_nodes: int = 200) -> dict[str, Any]:
    """Derive a proof-structure tree from the tactic script of a declaration.

    This is deliberately conservative: subgoal *statements* are only recovered for
    `have`/`show` lines (where the goal is written down); other steps are labelled
    by their tactic text. The Lean backend replaces this with real goal states.
    """
    decls = parse_declarations(source, include_defs=True)
    target = None
    for decl in decls:
        if decl.name == lean_name or decl.name.split(".")[-1] == lean_name.split(".")[-1]:
            target = decl
            break
    if target is None:
        raise ValueError(f"declaration {lean_name!r} not found in source")

    lines = source.splitlines()
    root_node = {"id": "g0", "goal": target.signature_text, "tactic": "proof", "children": []}
    stack: list[tuple[int, dict[str, Any]]] = [(target.line, root_node)]
    counter = 1
    for raw in lines[target.line : target.end_line]:
        text = raw.rstrip()
        stripped = text.strip()
        if not stripped or stripped.startswith("--") or stripped.startswith("/-"):
            continue
        indent = len(text) - len(text.lstrip(" "))
        tactic_text = stripped.lstrip("· ").lstrip("| ").lstrip()
        if tactic_text.startswith(("--", "/-")):
            continue
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        goal = ""
        if tactic_text.startswith("have ") or tactic_text.startswith("show "):
            head = tactic_text.split(" := ", 1)[0]
            if " : " in head:
                goal = head.split(" : ", 1)[1]
            elif head.startswith("show "):
                goal = head[len("show ") :]
        node = {
            "id": f"g{counter}",
            "goal": goal,
            "tactic": tactic_text[:160],
            "children": [],
        }
        counter += 1
        parent["children"].append(node)
        stack.append((indent, node))
        if counter > max_nodes:
            break
    return {"theorem": lean_name, "backend": "source-heuristic", "tree": root_node}


__all__ = [
    "LocalDeclaration",
    "collect_declarations",
    "discover_repo_lean_files",
    "extract_dag_from_source",
    "extract_proof_tree_from_source",
    "module_name_for",
]
