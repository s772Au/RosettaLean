/-
  #rosettalean_tree: extract the proof structure tree of a declaration's elaborated
  proof term.

  Honest scope: the goal stacks of individual tactic steps are not stored in the
  compiled environment, so a *compiled*.olean cannot reproduce per-tactic goals. The
  environment does store the elaborated proof term, which is what this command walks:
  every node labels the head constant of an application spine and lists its arguments
  as children. This exposes the real proof-term structure (which lemma is applied to
  which proof of which subgoal) without inventing data.

  For true per-tactic goal states the extractor must run during elaboration of the
  source file; that mode is served by the --file extraction driver, which places the
  command in a wrapper module that re-elaborates the target module's imports. The
  artifact produced here is labelled ("backend": "lean-meta", "kind":
  "proof-term-structure") so downstream tooling can tell the two apart.
-/
import RosettaLeanMeta.Basic

open Lean Elab Command

namespace RosettaLeanMeta

/-- Split an expression into its application head and explicit arguments. -/
partial def appSpine (e : Expr) : Expr × List Expr :=
  match e with
  | .app f a =>
    let (head, args) := appSpine f
    (head, args ++ [a])
  | _ => (e, [])

/-- Label for the head of an application spine. -/
def headLabel (e : Expr) : String :=
  match e with
  | .const n _ => nameToString n
  | .fvar _ => "local hypothesis"
  | .bvar _ => "bound variable"
  | .forallE _ _ _ _ => "lambda / forall"
  | .lam _ _ _ _ => "lambda"
  | .letE _ _ _ _ _ => "let"
  | .mdata _ _ => "annotated"
  | .proj _ _ _ => "projection"
  | _ => "term"

/-- Children of a proof-term node: the arguments of the application spine. -/
partial def childrenJson (args : List Expr) (path : String) (idx : Nat) (depth : Nat) : List String :=
  match args with
  | [] => []
  | a :: rest =>
    treeNodeJson a (path ++ "." ++ toString idx) (depth + 1)
      :: childrenJson rest path (idx + 1) depth

/-- JSON for one proof-term tree node. -/
partial def treeNodeJson (e : Expr) (path : String) (depth : Nat) : String :=
  let (head, args) := appSpine e
  let label := headLabel head
  let children :=
    if depth >= 8 then [] else childrenJson args path 0 depth
  jsonObj [
    ("id", jsonStr path),
    ("goal", jsonStr ""),
    ("tactic", jsonStr (if label.isEmpty then "term" else label)),
    ("children", jsonArr children)
  ]

/-- Extract the tree and write it to *outPath*. -/
def runTreeExtraction (decl outPath : String) : CommandElabM Unit := do
  let env ← getEnv
  let declName := nameFromString decl
  match env.find? declName with
  | none => throwError "RosettaLean: declaration {decl} not found in the environment"
  | some ci =>
    match constantValue? ci with
    | none => throwError "RosettaLean: {decl} has no elaborated proof term (axiom or opaque?)"
    | some value =>
      let rootGoal := "elaborated proof term of " ++ decl
      let root := jsonObj [
        ("id", jsonStr "t0"),
        ("goal", jsonStr rootGoal),
        ("tactic", jsonStr "proof term"),
        ("children", jsonArr (childrenJson (appSpine value).2 "t0" 0 0))
      ]
      let json := jsonObj [
        ("theorem", jsonStr decl),
        ("backend", jsonStr "lean-meta"),
        ("kind", jsonStr "proof-term-structure"),
        ("note", jsonStr
          "Nodes label the head constant of each application spine of the elaborated proof term. \
          Goal stacks per tactic step require source-level elaboration."),
        ("tree", root)
      ]
      liftIO (IO.FS.writeFile outPath json)

syntax (name := rosettaleanTreeCmd) "#rosettalean_tree" term term : command

@[command_elab rosettaleanTreeCmd]
def elabRosettaLeanTree : CommandElab := fun stx => do
  let decl ←
    match stx[1].isStrLit? with
    | some s => pure s
    | none => throwError "RosettaLean: expected a string literal declaration name"
  let out ←
    match stx[2].isStrLit? with
    | some s => pure s
    | none => throwError "RosettaLean: expected a string literal output path"
  runTreeExtraction decl out

end RosettaLeanMeta
