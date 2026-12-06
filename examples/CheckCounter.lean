import Counter

open RTL2Lean
open RTL2Lean.Generated

private def bits3 (n : Nat) : Array Bool :=
  #[n.testBit 0, n.testBit 1, n.testBit 2]

private def checkTransition (current : Nat) (enabled reset : Bool) : Bool :=
  let expected := if reset then 0 else if enabled then (current + 1) % 8 else current
  let edges := counter.registers.map (·.clock)
  match counter.step #[#[false], #[enabled], #[reset]] (bits3 current) edges with
  | .ok step => step.outputs == #[bits3 current] && step.nextState == bits3 expected
  | .error _ => false

example : counter.initialState = #[some false, some false, some false] := by cbv

example : (List.range 8).all (fun current =>
    [false, true].all fun enabled =>
      [false, true].all fun reset => checkTransition current enabled reset) = true := by cbv
