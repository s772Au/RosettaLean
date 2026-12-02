/-
  Low-level helpers for the RosettaLean extractor: deterministic JSON rendering
  without external dependencies, Lean name utilities, and expression walkers.
-/
import Lean

open Lean

namespace RosettaLeanMeta

-- ---------------------------------------------------------------------------
-- JSON rendering (manual, dependency-free, deterministic)
-- ---------------------------------------------------------------------------

/-- Escape a string for inclusion in a JSON string literal. -/
def jsonEscape (s : String) : String :=
  ((s.replace "\\" "\\\\").replace "\"" "\\\"").replace "\n" "\\n"
    |>.replace "\r" "\\r" |>.replace "\t" "\\t"

def jsonStr (s : String) : String := "\"" ++ jsonEscape s ++ "\""

def jsonNum (n : Nat) : String := toString n

def jsonBool (b : Bool) : String := if b then "true" else "false"

def joinWith (sep : String) : List String → String
  | [] => ""
  | [x] => x
  | x :: xs => x ++ sep ++ joinWith sep xs

def jsonArr (items : List String) : String := "[" ++ joinWith "," items ++ "]"

def jsonObj (fields : List (String × String)) : String :=
  "{" ++ joinWith "," (fields.map fun kv => jsonStr kv.1 ++ ":" ++ kv.2) ++ "}"

def jsonOptStr : Option String → String
  | none => "null"
  | some s => jsonStr s

-- ---------------------------------------------------------------------------
-- Name utilities
-- ---------------------------------------------------------------------------

/-- Build a hierarchical Lean name from a dotted string ("A.B.c" -> A.B.c). -/
def nameFromString (s : String) : Name :=
  (s.splitOn ".").foldl (fun acc part => Name.str acc part) Name.anonymous

/-- Render a name without the leading "anonymous." prefix issues. -/
def nameToString (n : Name) : String := n.toString

-- ---------------------------------------------------------------------------
-- Expression walkers
-- ---------------------------------------------------------------------------

/-- Number of AST nodes in an expression (a cheap, backend-independent size). -/
partial def exprSize (e : Expr) : Nat :=
  match e with
  | .const _ _ => 1
  | .app f a => 1 + exprSize f + exprSize a
  | .lam _ t b _ => 1 + exprSize t + exprSize b
  | .forallE _ t b _ => 1 + exprSize t + exprSize b
  | .letE _ t v b _ => 1 + exprSize t + exprSize v + exprSize b
  | .mdata _ b => 1 + exprSize b
  | .proj _ _ b => 1 + exprSize b
  | _ => 1

/-- All constants referenced by an expression (transitively through subterms). -/
partial def exprConsts (e : Expr) : List Name :=
  match e with
  | .const n _ => [n]
  | .app f a => exprConsts f ++ exprConsts a
  | .lam _ t b _ => exprConsts t ++ exprConsts b
  | .forallE _ t b _ => exprConsts t ++ exprConsts b
  | .letE _ t v b _ => exprConsts t ++ exprConsts v ++ exprConsts b
  | .mdata _ b => exprConsts b
  | .proj _ _ b => exprConsts b
  | _ => []

/-- The elaborated value (proof term / definition body) of a constant, if any. -/
def constantValue? (ci : ConstantInfo) : Option Expr :=
  match ci with
  | .defnInfo v => some v.value
  | .thmInfo v => some v.value
  | .opaqueInfo v => some v.value
  | _ => none

/-- The type of a constant. -/
def constantType (ci : ConstantInfo) : Expr :=
  match ci with
  | .defnInfo v => v.type
  | .thmInfo v => v.type
  | .axiomInfo v => v.type
  | .opaqueInfo v => v.type
  | .quotInfo v => v.type
  | .inductInfo v => v.type
  | .ctorInfo v => v.type
  | .recInfo v => v.type

/-- Coarse declaration kind used by the Proof DAG schema. -/
def constantKind (ci : ConstantInfo) : String :=
  match ci with
  | .defnInfo _ => "definition"
  | .thmInfo _ => "theorem"
  | .axiomInfo _ => "axiom"
  | .opaqueInfo _ => "opaque"
  | .quotInfo _ => "quot"
  | .inductInfo _ => "inductive"
  | .ctorInfo _ => "constructor"
  | .recInfo _ => "recursor"

/-- Read the local-declaration manifest: one dotted name per line. -/
def loadLocalNames (path : String) : IO (List Name) := do
  let contents ← IO.FS.readFile path
  let lines := contents.splitOn "\n"
  pure <| lines.filterMap fun line =>
    let trimmed := line.trimAscii.toString
    if trimmed.isEmpty then none else some (nameFromString trimmed)

/-- Membership test that does not require a decidable equality instance name. -/
def isLocal (locals : List Name) (n : Name) : Bool :=
  locals.any fun loc => loc == n

end RosettaLeanMeta
