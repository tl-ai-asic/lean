# RTL to Lean

`rtl_to_lean.py` turns synthesizable Verilog and the SystemVerilog subset
accepted by Yosys into a flattened JSON netlist and an executable Lean
`Netlist`. Yosys maps combinational logic to AND and inverter gates and
lowers synchronous resets and enables into logic on the register inputs.
[Yosys mapping passes](https://yosyshq.readthedocs.io/projects/yosys/en/v0.66/cmd/index_passes_techmap.html)

## Run the example

The [counter RTL](examples/counter.sv) has a checked-in
[JSON netlist](examples/Counter.json) and [Lean model](examples/Counter.lean).
With Elan on `PATH`, build the example using the pinned Lean 4.34.1 toolchain.

```sh
lake build CounterExample
```

[CheckCounter.lean](examples/CheckCounter.lean) checks the initial state and
all 32 combinations of state, enable and reset.

## Convert RTL

Use Python 3.10+ and Yosys on `PATH`. Pass the top module name and the
RTL sources in read order. The checked-in counter artifacts were generated
with Yosys 0.66 (commit `7f8fdfd8d7bc`).

```sh
python3 rtl_to_lean.py --top counter -o examples/Counter.lean examples/counter.sv
```

Convert a previously generated JSON netlist using the same emitter.

```sh
python3 rtl_to_lean.py --top counter --from-json examples/Counter.json -o build/Imported.lean
cmp examples/Counter.lean build/Imported.lean
```

For projects using Slang, pass a `.f` command file with `--slang-file`.
Source and include paths in the file resolve relative to that file. Use
`--slang-plugin` when Yosys loads `read_slang` from a shared library.

## Lean model

- The generated definition for `counter` is `RTL2Lean.Generated.counter`.
  Input and output ports are sorted by name. Bits are least significant first,
  including for ascending HDL ranges. Port range and signedness metadata are preserved.
- `Netlist.step` accepts one array of bits per input port, one state bit per
  register in Q-wire order, and the clock edges to apply. It returns the
  outputs before the selected edges and the state after all selected edges.
  Supply data and reset levels sampled before the edges. An empty edge array
  evaluates combinational outputs and applies asserted asynchronous resets.
- Flip-flops can use either edge of a top-level input. Asynchronous reset
  signals must be top-level inputs or constants. `initialState` gives
  `some bit` for a specified power-up value and `none` for an unconstrained bit.
  [Yosys flip-flop semantics](https://yosyshq.readthedocs.io/projects/yosys/en/v0.66/cell/gate_reg_ff.html)
- The emitter rejects unsupported cells, surviving X/Z values, inout ports
  and invalid connectivity. The model uses two-valued logic and describes
  the result of synthesis.

## Reproducibility

Use the same Yosys build and synthesis libraries, the same ordered source
paths and contents, and the same top. Yosys records its build and source
locations in the JSON. The emitter uses stable port and register order and
topologically sorts the gates with wire IDs as tie breakers.

```sh
python3 rtl_to_lean.py --top counter -o build/Counter.lean examples/counter.sv
cmp examples/Counter.json build/Counter.json
cmp examples/Counter.lean build/Counter.lean
```
