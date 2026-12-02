/-
  #rosettalean_dag: extract a Proof DAG from the compiled Lean.Environment.

  The command must be elaborated in a wrapper module that imports the target
  module, e.g.

      import RosettaLeanMeta
      import MyProject.Theorems.Foo
      #rosettalean_dag "MyProject.Foo.theorem_name" "dag.json" "local_names.txt"

  local_names.txt lists one dotted declaration name per line: everything listed is
  classified as project layer, everything else as infrastructure (SBOM material).

  The emitted JSON follows spec/schemas/dag.schema.json. Graph metrics (depth,
  fanout, metrics block) are recomputed by the Python driver via finalize_dag, so
  the file written here uses zeroed placeholders for those fields.
-/
import Std
import RosettaLeanMeta.Basic

open Lean Elab Command

namespace RosettaLeanMeta

structure Node where
  name : Name
  kind : String
  layer : String
  statementSize : Nat
  proofSize : Nat
  deps : List (Name × String)
deriving Inhabited

/-- Kind of a dependency edge given where the constant occurs. -/
def depKind (typeConsts valueConsts : List Name) (n : Name) : String :=
  let inType := typeConsts.any fun c => c == n
  let inValue := valueConsts.any fun c => c == n
  if inType && inValue then "both" else if inType then "type" else "value"

/-- Unique dependency names from the type and value constants. -/
def depNames (typeConsts valueConsts : List Name) : List Name :=
  let rec go (xs : List Name) (seen : Std.HashSet Name) (acc : List Name) : List Name :=
    match xs with
    | [] => acc.reverse
    | n :: rest =>
      if seen.contains n then go rest seen acc
      else go rest (seen.insert n) (n :: acc)
  go (typeConsts ++ valueConsts) ({}) []

/-- Breadth-first collection of the dependency closure around a declaration. -/
partial def collectNodes (env : Environment) (locals : List Name)
    (queue : List Name) (seen : Std.HashSet Name) (acc : List Node) : List Node :=
  match queue with
  | [] => acc
  | n :: rest =>
    if seen.contains n then
      collectNodes env locals rest seen acc
    else
      let seen' := seen.insert n
      match env.find? n with
      | none => collectNodes env locals rest seen' acc
      | some ci =>
          let typ := constantType ci
          let typeConsts := exprConsts typ
          let valueConsts := match constantValue? ci with
            | some v => exprConsts v
            | none => []
          let depList := depNames typeConsts valueConsts
          let node : Node := {
            name := n,
            kind := constantKind ci,
            layer := if isLocal locals n then "project" else "infrastructure",
            statementSize := exprSize typ,
            proofSize := match constantValue? ci with
              | some v => exprSize v
              | none => 0,
            deps := depList.map fun d => (d, depKind typeConsts valueConsts d)
          }
          collectNodes env locals (depList ++ rest) seen' (node :: acc)

/-- Last component of a dotted name. -/
def lastPart (s : String) : String :=
  (s.splitOn ".").foldl (fun _ part => part) s

/-- JSON object for one DAG node. -/
def nodeJson (node : Node) (isRoot : Bool) : String :=
  let rendered := nameToString node.name
  jsonObj [
    ("id", jsonStr rendered),
    ("short", jsonStr (lastPart rendered)),
    ("kind", jsonStr node.kind),
    ("layer", jsonStr node.layer),
    ("declared_in_repo", jsonBool (node.layer == "project")),
    ("expr_size", jsonNum (node.statementSize + node.proofSize)),
    ("statement_size", jsonNum node.statementSize),
    ("proof_size", jsonNum node.proofSize),
    ("depth", jsonNum 0),
    ("fanout", jsonNum 0),
    ("is_root", jsonBool isRoot),
    ("depends_on", jsonArr (node.deps.map fun d => jsonStr (nameToString d.1)))
  ]

/-- JSON array of edges for all nodes. -/
def edgesJson (nodes : List Node) : String :=
  let rec go (rest : List Node) (acc : List String) : List String :=
    match rest with
    | [] => acc
    | n :: tail =>
      let own := n.deps.map fun d => jsonObj [
        ("from", jsonStr (nameToString n.name)),
        ("to", jsonStr (nameToString d.1)),
        ("kind", jsonStr d.2)
      ]
      go tail (acc ++ own)
  jsonArr (go nodes [])

/-- Total number of dependency edges. -/
def edgeCount (nodes : List Node) : Nat :=
  nodes.foldl (fun acc n => acc + n.deps.length) 0

/-- JSON for the whole DAG artifact (metrics zeroed; recomputed by the driver). -/
def dagJson (target : Name) (nodes : List Node) : String :=
  let isRoot : Node → Bool := fun n => n.name == target
  let project := (nodes.filter fun n => n.layer == "project").map fun n => jsonStr (nameToString n.name)
  let infra := (nodes.filter fun n => n.layer == "infrastructure").map fun n => jsonStr (nameToString n.name)
  let targetKind :=
    match nodes.find? isRoot with
    | some n => n.kind
    | none => "unknown"
  jsonObj [
    ("schema_version", jsonStr "1.0"),
    ("target", jsonObj [
      ("name", jsonStr (nameToString target)),
      ("kind", jsonStr targetKind),
      ("source_file", jsonStr ""),
      ("statement", jsonStr "")
    ]),
    ("generator", jsonObj [
      ("backend", jsonStr "lean-meta"),
      ("version", jsonStr "0.1.0"),
      ("toolchain", jsonStr "")
    ]),
    ("generated_at", jsonStr "1970-01-01T00:00:00Z"),
    ("nodes", jsonArr (nodes.map fun n => nodeJson n (isRoot n))),
    ("edges", edgesJson nodes),
    ("roots", jsonArr [jsonStr (nameToString target)]),
    ("sbom", jsonObj [
      ("infrastructure", jsonArr infra),
      ("project", jsonArr project)
    ]),
    ("metrics", jsonObj [
      ("node_count", jsonNum nodes.length),
      ("edge_count", jsonNum (edgeCount nodes)),
      ("infrastructure_count", jsonNum infra.length),
      ("project_count", jsonNum project.length),
      ("max_depth", jsonNum 0)
    ])
  ]

private def parseStringArg (stx : Syntax) : CommandElabM String :=
  match stx.isStrLit? with
  | some s => pure s
  | none => throwError "RosettaLean: expected a string literal argument, got {stx}"

/-- Extract the DAG for *decl* and write it to *outPath*. -/
def runDagExtraction (decl outPath localsPath : String) : CommandElabM Unit := do
  let env ← getEnv
  let declName := nameFromString decl
  let locals ← liftIO (loadLocalNames localsPath)
  match env.find? declName with
  | none => throwError "RosettaLean: declaration {decl} not found in the environment"
  | some _ =>
    let nodes := collectNodes env locals [declName] ({}) []
    let json := dagJson declName nodes
    liftIO (IO.FS.writeFile outPath json)

syntax (name := rosettaleanDagCmd) "#rosettalean_dag" term:max term:max term:max : command

@[command_elab rosettaleanDagCmd]
def elabRosettaLeanDag : CommandElab := fun stx => do
  let decl ← parseStringArg stx[1]
  let out ← parseStringArg stx[2]
  let locals ← parseStringArg stx[3]
  runDagExtraction decl out locals

end RosettaLeanMeta
