/-
  #rosettalean_type: serialise the kernel-level type of a declaration.

  Statement pinning cannot rely on token equality alone: shadowing imports,
  notation or local definitions can make the same token sequence elaborate to a
  different type. This command emits a canonical, metadata-free JSON tree of the
  elaborated ConstantInfo.type so the Python admission pipeline can compare the
  base and head revisions semantically:

      #rosettalean_type "MyProject.theorem" "type.json"

  Binder names and source positions are erased; binder info, const names,
  universe structure and application shape are preserved.
-/
import Std
import RosettaLeanMeta.Basic

open Lean Elab Command

namespace RosettaLeanMeta

/-- Structural serialisation of a universe level (no ToString dependency). -/
partial def levelJson (l : Level) : String :=
  match l with
  | .zero => jsonStr "0"
  | .succ inner => "[" ++ jsonStr "succ" ++ "," ++ levelJson inner ++ "]"
  | .max a b => "[" ++ jsonStr "max" ++ "," ++ levelJson a ++ "," ++ levelJson b ++ "]"
  | .imax a b => "[" ++ jsonStr "imax" ++ "," ++ levelJson a ++ "," ++ levelJson b ++ "]"
  | .param n => jsonStr ("param:" ++ nameToString n)
  | .mvar _ => jsonStr "mvar"

def binderInfoTag : BinderInfo → String
  | .default => "default"
  | .implicit => "implicit"
  | .strictImplicit => "strictImplicit"
  | .instImplicit => "instImplicit"

/-- Canonical JSON for an elaborated expression. -/
partial def exprJson (e : Expr) : String :=
  match e with
  | .bvar i => jsonObj [("k", jsonStr "bvar"), ("i", jsonNum i)]
  | .fvar _ => jsonObj [("k", jsonStr "fvar")]
  | .mvar _ => jsonObj [("k", jsonStr "mvar")]
  | .sort l => jsonObj [("k", jsonStr "sort"), ("l", levelJson l)]
  | .const n ls => jsonObj [
      ("k", jsonStr "const"),
      ("n", jsonStr (nameToString n)),
      ("ls", jsonArr (ls.map levelJson))
    ]
  | .app f a => jsonObj [
      ("k", jsonStr "app"),
      ("f", exprJson f),
      ("a", exprJson a)
    ]
  | .lam _ t b bi => jsonObj [
      ("k", jsonStr "lam"),
      ("bi", jsonStr (binderInfoTag bi)),
      ("t", exprJson t),
      ("b", exprJson b)
    ]
  | .forallE _ t b bi => jsonObj [
      ("k", jsonStr "forall"),
      ("bi", jsonStr (binderInfoTag bi)),
      ("t", exprJson t),
      ("b", exprJson b)
    ]
  | .letE _ t v b _ => jsonObj [
      ("k", jsonStr "let"),
      ("t", exprJson t),
      ("v", exprJson v),
      ("b", exprJson b)
    ]
  | .lit l =>
    match l with
    | .natVal n => jsonObj [("k", jsonStr "lit"), ("v", jsonStr ("nat:" ++ toString n))]
    | .strVal s => jsonObj [("k", jsonStr "lit"), ("v", jsonStr ("str:" ++ s))]
  | .mdata _ b => exprJson b
  | .proj n i b => jsonObj [
      ("k", jsonStr "proj"),
      ("n", jsonStr (nameToString n)),
      ("i", jsonNum i),
      ("b", exprJson b)
    ]

/-- JSON for the elaborated type of *decl*, or an error if the constant is missing. -/
def typeJson (decl : Name) : CommandElabM String := do
  let env ← getEnv
  match env.find? decl with
  | none => throwError "RosettaLean: declaration {nameToString decl} not found in the environment"
  | some ci =>
    pure <| jsonObj [
      ("declaration", jsonStr (nameToString decl)),
      ("type", exprJson (constantType ci))
    ]

/-- Wrapper used by the Python driver. -/
def runTypeExtraction (decl outPath : String) : CommandElabM Unit := do
  let json ← typeJson (nameFromString decl)
  liftIO (IO.FS.writeFile outPath json)

syntax (name := rosettaleanTypeCmd) "#rosettalean_type" term:max term:max : command

@[command_elab rosettaleanTypeCmd]
def elabRosettaLeanType : CommandElab := fun stx => do
  let decl ←
    match stx[1].isStrLit? with
    | some s => pure s
    | none => throwError "RosettaLean: expected a string literal declaration name"
  let out ←
    match stx[2].isStrLit? with
    | some s => pure s
    | none => throwError "RosettaLean: expected a string literal output path"
  runTypeExtraction decl out

end RosettaLeanMeta
