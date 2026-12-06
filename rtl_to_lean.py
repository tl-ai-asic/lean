"""Synthesize RTL with Yosys and emit an executable Lean netlist."""

import argparse
import heapq
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path


Bit = int | str

GATE_OPS = {
    "$_BUF_": ("buf", ("A",)),
    "$_NOT_": ("inv", ("A",)),
    "$_AND_": ("and2", ("A", "B")),
}
FLIP_FLOP = re.compile(r"\$_DFF_([NP])(?:([NP])([01]))?_")
LEAN_STRING_ESCAPES = {
    **{code: f"\\u{code:04x}" for code in range(32)},
    ord('"'): r'\"',
    ord("\\"): r"\\",
}


class FlowError(ValueError):
    pass


@dataclass(frozen=True)
class Port:
    name: str
    bits: tuple[Bit, ...]
    offset: int
    ascending: bool
    signed: bool


@dataclass(frozen=True)
class Gate:
    name: str
    output: int
    op: str
    inputs: tuple[Bit, ...]


@dataclass(frozen=True)
class Reset:
    signal: Bit
    active_high: bool
    value: bool


@dataclass(frozen=True)
class Register:
    q: int
    d: Bit
    clock: int
    rising: bool
    reset: Reset | None
    init: bool | None


@dataclass(frozen=True)
class Netlist:
    inputs: list[Port]
    outputs: list[Port]
    gates: list[Gate]
    registers: list[Register]


def object_at(value, context: str) -> dict:
    if not isinstance(value, dict):
        raise FlowError(f"{context}: expected a JSON object")
    return value


def bit_vector(value, context: str) -> list:
    if not isinstance(value, list):
        raise FlowError(f"{context}: expected a bit vector")
    return value


def read_wire(bit, context: str) -> int:
    if type(bit) is not int or bit < 0:
        raise FlowError(f"{context}: expected a wire ID, got {bit!r}")
    return bit


def read_bit(bit, context: str) -> Bit:
    if bit in ("0", "1"):
        return bit
    if bit in ("x", "z"):
        raise FlowError(f"{context}: {bit.upper()} bit is outside the two-state model")
    return read_wire(bit, context)


def init_by_wire(netnames: dict) -> dict[int, bool]:
    inits = {}
    for name, entry in sorted(netnames.items()):
        context = f"net {name!r}"
        net = object_at(entry, context)
        init = object_at(net.get("attributes", {}), context).get("init")
        if init is None:
            continue
        bits = bit_vector(net.get("bits"), context)
        if not isinstance(init, str) or len(init) != len(bits) or set(init) - set("01x"):
            raise FlowError(f"{context}: invalid init bit vector {init!r}")
        # Yosys prints the init attribute MSB first and the connections LSB first.
        for bit, digit in zip(bits, reversed(init)):
            if digit == "x" or bit == digit:
                continue
            wire = read_wire(bit, f"{context} init")
            value = digit == "1"
            if wire in inits and inits[wire] != value:
                raise FlowError(f"{context}: conflicting init values on wire {wire}")
            inits[wire] = value
    return inits


def topological_order(gates: dict[int, Gate]) -> list[Gate]:
    dependents = {wire: [] for wire in gates}
    pending = {}
    for wire, gate in gates.items():
        dependencies = {bit for bit in gate.inputs if bit in gates}
        pending[wire] = len(dependencies)
        for dependency in dependencies:
            dependents[dependency].append(wire)

    ready = [wire for wire, count in pending.items() if count == 0]
    heapq.heapify(ready)
    ordered = []
    while ready:
        wire = heapq.heappop(ready)
        ordered.append(gates[wire])
        for target in dependents[wire]:
            pending[target] -= 1
            if pending[target] == 0:
                heapq.heappush(ready, target)
    if len(ordered) != len(gates):
        stuck = min(wire for wire, count in pending.items() if count)
        raise FlowError(f"combinational cycle blocks cell {gates[stuck].name!r}")
    return ordered


def parse_netlist(document, top: str) -> Netlist:
    root = object_at(document, "netlist")
    modules = object_at(root.get("modules"), "modules")
    if top not in modules:
        raise FlowError(f"top module {top!r} not found")
    module = object_at(modules[top], f"top module {top!r}")
    attributes = object_at(module.get("attributes", {}), "module attributes")
    if any(str(attributes.get(name, 0)).strip("0") for name in ("blackbox", "whitebox")):
        raise FlowError(f"top module {top!r} is a black box or white box")
    if module.get("memories"):
        raise FlowError("netlist contains unmapped memories")

    drivers: dict[int, str] = {}
    reads: list[tuple[Bit, str]] = []

    def add_driver(wire: int, source: str) -> None:
        if wire in drivers:
            raise FlowError(f"wire {wire} has multiple drivers: {drivers[wire]} and {source}")
        drivers[wire] = source

    inputs = []
    outputs = []
    for name, entry in sorted(object_at(module.get("ports"), "ports").items()):
        context = f"port {name!r}"
        port = object_at(entry, context)
        direction = port.get("direction")
        if direction not in ("input", "output"):
            raise FlowError(f"{context}: unsupported direction {direction!r}")
        offset = port.get("offset", 0)
        ascending = port.get("upto", 0)
        signed = port.get("signed", 0)
        if type(offset) is not int or ascending not in (0, 1) or signed not in (0, 1):
            raise FlowError(f"{context}: invalid port range metadata")
        raw_bits = bit_vector(port.get("bits"), context)
        if direction == "input":
            bits = tuple(read_wire(bit, context) for bit in raw_bits)
            for wire in bits:
                add_driver(wire, context)
            inputs.append(Port(name, bits, offset, bool(ascending), bool(signed)))
        else:
            bits = tuple(read_bit(bit, context) for bit in raw_bits)
            reads.extend((bit, context) for bit in bits)
            outputs.append(Port(name, bits, offset, bool(ascending), bool(signed)))

    input_wires = set(drivers)
    inits = init_by_wire(object_at(module.get("netnames", {}), "netnames"))
    gates = {}
    registers = []
    for name, entry in sorted(object_at(module.get("cells"), "cells").items()):
        context = f"cell {name!r}"
        cell = object_at(entry, context)
        kind = cell.get("type")
        if not isinstance(kind, str):
            raise FlowError(f"{context}: expected a cell type")
        if kind == "$scopeinfo":
            continue
        context += f" ({kind})"
        gate_op = GATE_OPS.get(kind)
        flip_flop = FLIP_FLOP.fullmatch(kind)
        if gate_op:
            op, input_pins = gate_op
            output_pin = "Y"
        elif flip_flop:
            edge, reset_level, reset_value = flip_flop.groups()
            input_pins = ("C", "D", "R") if reset_level else ("C", "D")
            output_pin = "Q"
        else:
            raise FlowError(f"{context}: unsupported cell in the flattened AND/inverter netlist")
        connections = object_at(cell.get("connections"), context)
        if cell.get("parameters") or set(connections) != {*input_pins, output_pin}:
            raise FlowError(f"{context}: unexpected parameters or pins")
        pins = {}
        for pin, connection in connections.items():
            if not isinstance(connection, list) or len(connection) != 1:
                raise FlowError(f"{context}.{pin}: expected a one-bit connection")
            pins[pin] = read_bit(connection[0], f"{context}.{pin}")
        output = read_wire(pins[output_pin], f"{context}.{output_pin}")
        add_driver(output, context)
        if gate_op:
            args = tuple(pins[pin] for pin in input_pins)
            reads.extend((pins[pin], f"{context}.{pin}") for pin in input_pins)
            gates[output] = Gate(name, output, op, args)
        else:
            clock = pins["C"]
            if clock not in input_wires:
                raise FlowError(f"{context}.C: clock must be a top-level input bit")
            reset = None
            if reset_level:
                signal = pins["R"]
                if type(signal) is int and signal not in input_wires:
                    raise FlowError(f"{context}.R: async reset must be an input bit or constant")
                reset = Reset(signal, reset_level == "P", reset_value == "1")
            reads.append((pins["D"], f"{context}.D"))
            registers.append(
                Register(output, pins["D"], clock, edge == "P", reset, inits.pop(output, None))
            )

    if inits:
        raise FlowError(f"init on wire {min(inits)} has no supported register")
    for bit, context in reads:
        if type(bit) is int and bit not in drivers:
            raise FlowError(f"{context}: wire {bit} has no driver")
    return Netlist(
        inputs, outputs, topological_order(gates), sorted(registers, key=lambda reg: reg.q)
    )


def lean_bool(value: bool) -> str:
    return "true" if value else "false"


def lean_bit(bit: Bit) -> str:
    if type(bit) is int:
        return f".wire {bit}"
    return f".const {lean_bool(bit == '1')}"


def lean_port(port: Port, *, input_port: bool) -> str:
    name = port.name.translate(LEAN_STRING_ESCAPES)
    bits = ", ".join(str(bit) if input_port else lean_bit(bit) for bit in port.bits)
    fields = [f'name := "{name}"', f"bits := #[{bits}]"]
    if port.offset:
        fields.append(f"offset := {port.offset}")
    if port.ascending:
        fields.append("ascending := true")
    if port.signed:
        fields.append("isSigned := true")
    return "{ " + ", ".join(fields) + " }"


def lean_gate(gate: Gate) -> str:
    inputs = " ".join(f"({lean_bit(bit)})" for bit in gate.inputs)
    return f"{{ output := {gate.output}, op := .{gate.op} {inputs} }}"


def lean_register(register: Register) -> str:
    clock = f"{{ wire := {register.clock}, rising := {lean_bool(register.rising)} }}"
    fields = [f"q := {register.q}", f"d := {lean_bit(register.d)}", f"clock := {clock}"]
    if register.reset is not None:
        reset = register.reset
        fields.append(
            f"reset := some {{ signal := {lean_bit(reset.signal)}, "
            f"activeHigh := {lean_bool(reset.active_high)}, value := {lean_bool(reset.value)} }}"
        )
    if register.init is not None:
        fields.append(f"init := some {lean_bool(register.init)}")
    return "{ " + ", ".join(fields) + " }"


def lean_array(entries: list[str], indent: str = "") -> str:
    if not entries:
        return "#[]"
    content = ",\n".join(f"{indent}  {entry}" for entry in entries)
    return f"#[\n{content}\n{indent}]"


def render_lean(netlist: Netlist, top: str) -> str:
    fields = [
        ("inputs", "Port Nat", [lean_port(port, input_port=True) for port in netlist.inputs]),
        ("outputs", "Port Bit", [lean_port(port, input_port=False) for port in netlist.outputs]),
        ("gates", "Gate", [lean_gate(gate) for gate in netlist.gates]),
        ("registers", "Register", [lean_register(register) for register in netlist.registers]),
    ]
    lines = [
        "-- Generated by rtl_to_lean.py.",
        "import RTL2Lean",
        "",
        "namespace RTL2Lean.Generated",
        "",
    ]
    body = []
    # Separate declarations keep large gate arrays within Lean's compiler limits.
    chunk_size = 256
    for field, element_type, entries in fields:
        if len(entries) <= chunk_size:
            body.append(f"  {field} := {lean_array(entries, indent='  ')}")
            continue
        chunks = []
        for start in range(0, len(entries), chunk_size):
            name = f"{field}Chunk{len(chunks)}"
            chunk = lean_array(entries[start : start + chunk_size])
            lines.extend([f"private def {name} : Array ({element_type}) := {chunk}", ""])
            chunks.append(name)
        body.append(f"  {field} := (#[{', '.join(chunks)}]).flatten")
    lines.extend([f"def «{top}» : Netlist := {{", *body])
    lines.extend(["}", "", "end RTL2Lean.Generated", ""])
    return "\n".join(lines)


def yosys_path(path: Path) -> str:
    name = str(path) if path.is_absolute() else f"./{path}"
    if any(char in name for char in ('"', "\\", "\n", "\r")):
        raise FlowError(f"path cannot be quoted in a Yosys script: {path}")
    return f'"{name}"'


def synthesis_commands(top: str, netlist: Path) -> str:
    return (
        f"synth -top {top} -flatten -noabc\n"
        "dffunmap\n"
        "aigmap\n"
        "check -assert\n"
        f"write_json -noscopeinfo {yosys_path(netlist)}\n"
    )


def synthesize(
    sources: list[Path],
    top: str,
    *,
    slang_file: Path | None = None,
    slang_plugin: Path | None = None,
) -> bytes:
    with tempfile.TemporaryDirectory(prefix="rtl-to-lean-") as directory:
        script = Path(directory) / "synth.ys"
        netlist = Path(directory) / "netlist.json"
        command = ["yosys", "-Q", "-T"]
        cwd = None
        netlist_target = netlist
        if slang_file is None:
            filenames = " ".join(yosys_path(source) for source in sources)
            frontend = f"read_verilog -sv {filenames}\n"
            command.append("-q")
        else:
            if slang_plugin is not None:
                command.extend(["-m", str(slang_plugin.resolve())])
            # Slang resolves nested -F paths relative to the referenced command file.
            command_file = Path(directory) / "sources.f"
            command_file.write_text(
                f"-F {yosys_path(slang_file.resolve())}\n", encoding="utf-8"
            )
            frontend = f"read_slang --top {top} -f {command_file.name}\n"
            cwd = directory
            netlist_target = Path(netlist.name)
        script.write_text(
            frontend + synthesis_commands(top, netlist_target),
            encoding="utf-8",
        )
        try:
            result = subprocess.run(
                [*command, "-s", str(script)],
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "LC_ALL": "C"},
            )
        except FileNotFoundError as error:
            raise FlowError("yosys is required on PATH for RTL input") from error
        if result.returncode:
            diagnostics = "\n".join((result.stdout + result.stderr).splitlines()[-40:])
            raise FlowError(f"Yosys exited with code {result.returncode}\n{diagnostics}")
        if slang_file is None:
            sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        return netlist.read_bytes()


def write_outputs(outputs: dict[Path, bytes]) -> None:
    staged = []
    try:
        for path, content in outputs.items():
            if path.is_dir():
                raise FlowError(f"output is a directory: {path}")
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=path.parent, prefix=f".{path.name}.", delete=False
            ) as file:
                staged.append((Path(file.name), path))
                file.write(content)
        for temporary, destination in staged:
            temporary.replace(destination)
    finally:
        for temporary, _ in staged:
            temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--top", required=True, help="top module name")
    parser.add_argument("-o", "--output", required=True, type=Path, help="output .lean file")
    parser.add_argument("--from-json", type=Path, help="read an existing Yosys gate netlist")
    parser.add_argument(
        "--slang-file", type=Path, help="Slang command file with paths relative to the file"
    )
    parser.add_argument("--slang-plugin", type=Path, help="optional Yosys plugin providing read_slang")
    parser.add_argument("sources", type=Path, nargs="*", help="Verilog/SystemVerilog files in read order")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", args.top):
        parser.error("--top must be an unescaped Verilog identifier")
    if sum(bool(mode) for mode in (args.sources, args.from_json, args.slang_file)) != 1:
        parser.error("provide exactly one of RTL source files, --slang-file, or --from-json")
    if args.slang_plugin and not args.slang_file:
        parser.error("--slang-plugin requires --slang-file")
    if args.output.suffix != ".lean":
        parser.error("--output must end in .lean")

    try:
        input_files = [path for path in (args.from_json, args.slang_file, args.slang_plugin) if path]
        input_files.extend(args.sources)
        destinations = [args.output]
        if not args.from_json:
            destinations.append(args.output.with_suffix(".json"))
        if {path.resolve() for path in input_files} & {path.resolve() for path in destinations}:
            raise FlowError("output path overlaps an input file")
        if args.from_json:
            raw_netlist = args.from_json.read_bytes()
        else:
            raw_netlist = synthesize(
                args.sources, args.top, slang_file=args.slang_file, slang_plugin=args.slang_plugin
            )
        model = parse_netlist(json.loads(raw_netlist), args.top)
        result = {args.output: render_lean(model, args.top).encode("utf-8")}
        if not args.from_json:
            result[args.output.with_suffix(".json")] = raw_netlist
        write_outputs(result)
    except (FlowError, OSError, UnicodeError, json.JSONDecodeError) as error:
        print(f"rtl_to_lean: {error}", file=sys.stderr)
        return 1
    for path in result:
        print(f"Wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
