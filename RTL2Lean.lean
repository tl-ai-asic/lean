import Std.Data.HashMap

namespace RTL2Lean

inductive Bit where
  | const (value : Bool)
  | wire (id : Nat)
  deriving DecidableEq, Repr

structure Port (α : Type) where
  name : String
  bits : Array α
  offset : Int := 0
  ascending : Bool := false
  isSigned : Bool := false
  deriving Repr

inductive GateOp where
  | buf (input : Bit)
  | inv (input : Bit)
  | and2 (left right : Bit)
  deriving Repr

structure Gate where
  output : Nat
  op : GateOp
  deriving Repr

structure ClockEdge where
  wire : Nat
  rising : Bool
  deriving BEq, DecidableEq, Repr

structure AsyncReset where
  signal : Bit
  activeHigh : Bool
  value : Bool
  deriving Repr

structure Register where
  q : Nat
  d : Bit
  clock : ClockEdge
  reset : Option AsyncReset := none
  init : Option Bool := none
  deriving Repr

structure Netlist where
  inputs : Array (Port Nat)
  outputs : Array (Port Bit)
  gates : Array Gate
  registers : Array Register
  deriving Repr

structure StepResult where
  outputs : Array (Array Bool)
  nextState : Array Bool
  deriving DecidableEq, Repr

private abbrev WireValues := Std.HashMap Nat Bool

private def Bit.read (values : WireValues) : Bit → Except String Bool
  | .const value => .ok value
  | .wire id =>
    match values[id]? with
    | some value => .ok value
    | none => .error s!"wire {id} has no value"

private def GateOp.eval (values : WireValues) : GateOp → Except String Bool
  | .buf input => input.read values
  | .inv input => do
    return !(← input.read values)
  | .and2 left right => do
    let a ← left.read values
    let b ← right.read values
    return a && b

/-- Power-up constraints in register order. A `none` bit is unconstrained. -/
def Netlist.initialState (netlist : Netlist) : Array (Option Bool) :=
  netlist.registers.map (·.init)

/--
Evaluate outputs from the current state with any asserted asynchronous resets applied.
Then apply the selected clock edges simultaneously to produce the next state.
The input bits represent the sampled values before the edges.
-/
def Netlist.step (netlist : Netlist) (inputs : Array (Array Bool)) (state : Array Bool)
    (edges : Array ClockEdge := #[]) : Except String StepResult := do
  if inputs.size != netlist.inputs.size then
    throw s!"expected {netlist.inputs.size} input ports, got {inputs.size}"
  if state.size != netlist.registers.size then
    throw s!"expected {netlist.registers.size} state bits, got {state.size}"

  let mut values : WireValues := {}
  for (port, bits) in netlist.inputs.zip inputs do
    if port.bits.size != bits.size then
      throw s!"input {port.name}: expected {port.bits.size} bits, got {bits.size}"
    for (wire, bit) in port.bits.zip bits do
      values := values.insert wire bit

  let forcedResets ← netlist.registers.mapM fun register => do
    let some reset := register.reset | return none
    let level ← reset.signal.read values
    return if level == reset.activeHigh then some reset.value else none

  for ((register, current), forced) in (netlist.registers.zip state).zip forcedResets do
    values := values.insert register.q (forced.getD current)
  for gate in netlist.gates do
    values := values.insert gate.output (← gate.op.eval values)

  let outputs ← netlist.outputs.mapM fun port => port.bits.mapM fun bit => bit.read values
  let nextState ← (netlist.registers.zip forcedResets).mapM fun (register, forced) => do
    if let some value := forced then
      return value
    let source := if edges.contains register.clock then register.d else Bit.wire register.q
    source.read values
  return { outputs, nextState }

end RTL2Lean
