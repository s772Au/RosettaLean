/-
  RosettaLeanMeta: Lean 4 metaprogramming extractor for Proof DAGs and proof trees.

  The library exposes two commands that run inside the target project's elaboration,
  where the compiled Lean.Environment of all imported modules is available:

    #rosettalean_dag "Namespace.theorem" "dag.json" "local_names.txt"
    #rosettalean_tree "Namespace.theorem" "tree.json"

  See lean_meta/README.md for the extraction contract.
-/
import RosettaLeanMeta.Basic
import RosettaLeanMeta.Dag
import RosettaLeanMeta.Tree
