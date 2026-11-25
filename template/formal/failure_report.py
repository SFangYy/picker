"""Explain a reachable assertion failure using its sampled ports and Yosys netlist."""
import json
import re


def _source(cell, path, lines):
    # The first Yosys location on a synthesized mux usually identifies its condition.
    src = cell.get("attributes", {}).get("src", "").split("|")[0]
    match = re.fullmatch(r"design\.sv:(\d+)\.\d+-\d+\.\d+", src)
    if match and 0 < (line := int(match[1])) <= len(lines):
        return f"{path}:{line}  {lines[line - 1].strip()}"
    return src or "(source unavailable)"


class OutputDrivers:
    """Follow whole-register outputs through muxes justified by witnessed values."""
    def __init__(self, module, source, row):
        self.source = source
        self.lines = source.read_text().splitlines()
        self.ports = module["ports"]
        self.cells = {}
        for cell in module["cells"].values():
            for port, direction in cell["port_directions"].items():
                if direction == "output":
                    bits = tuple(cell["connections"][port])
                    self.cells[bits] = cell
        self.levels = {"0": 0, "1": 1}
        for name, value in (row["inputs"] | row["before"]).items():
            for i, bit in enumerate(self.ports[name]["bits"]):
                if isinstance(bit, int):
                    self.levels[bit] = (value >> i) & 1

    def value(self, bits):
        if all(bit in self.levels for bit in bits):
            return sum(self.levels[bit] << i for i, bit in enumerate(bits))
        # A common guard compares a vector against a constant. Compare equal
        # widths only, so this partial evaluator never guesses sign extension.
        cell = self.cells.get(tuple(bits))
        if cell and cell["type"] == "$eq":
            a, b = (cell["connections"][key] for key in ("A", "B"))
            if len(a) == len(b) and all(bit in self.levels for bit in a + b):
                return int(self.value(a) == self.value(b))
        return None

    def explain(self, name, observed):
        bits = self.ports[name]["bits"]
        cell = self.cells.get(tuple(bits))
        if not cell or cell["type"] != "$dff":
            yield f"  {name}: unresolved (no direct full-width synchronous register)"
            return
        yield f"  {name} register: {_source(cell, self.source, self.lines)}"
        bits = cell["connections"]["D"]
        while (cell := self.cells.get(tuple(bits))) and cell["type"] == "$mux":
            connections = cell["connections"]
            select = self.value(connections["S"])
            if select is None:
                yield "    unresolved: select depends on an unobserved or unsupported expression"
                return
            yield f"    mux select={select}: {_source(cell, self.source, self.lines)}"
            bits = connections["B" if select else "A"]
        value = self.value(bits)
        if value is None:
            yield "    unresolved: selected data depends on unobserved or unsupported logic"
        elif value == observed:
            yield f"    selected data={value}, agrees with post-edge {name}={observed}"
        else:
            yield f"    unresolved: reconstructed data={value} differs from post-edge {name}={observed}"


def assertion_report(result, predicate, design, package):
    row = result.trace[-1]
    ports = design["ports"]
    lines = [f"{predicate.location}  assert {predicate.expression}",
             f"Failed at rising edge {row['edge']} of {result.clock}"]
    if indices := getattr(predicate, "loop_indices", {}):
        lines.append("  " + ", ".join(f"{k}={v}" for k, v in indices.items()))
    outputs = []
    for name in predicate.ports:
        width = ports[name]["width"]
        if ports[name]["direction"] == "input":
            lines.append(f"  pre  {name} = {row['inputs'][name]:0{width}b}")
        elif getattr(predicate, "sample", None) == "before_edge":
            lines.append(f"  pre  {name} = {row['before'][name]:0{width}b}")
        else:
            outputs.append(name)
            lines.append(f"  post {name} = {row['after'][name]:0{width}b} (pre={row['before'][name]:0{width}b})")
    comparison = predicate.comparison(row)
    if comparison is not None:
        left, right = comparison
        lines.append(f"  equality: left={left}, right={right}")
        if min(left, right) >= 0:
            mask = left ^ right
            bits = [str(i) for i in range(mask.bit_length()) if mask & (1 << i)]
            lines.append(f"  differing bits (LSB=0): {', '.join(bits)}")
    if outputs:
        netlist = package / "formal-debug" / "design.json"
        source = package / "formal-debug" / "design.sv"
        lines.append("RTL drivers at the failing edge (preprocessed source):")
        if netlist.is_file() and source.is_file():
            module = json.loads(netlist.read_text())["modules"][design["top"]]
            drivers = OutputDrivers(module, source, row)
            for name in outputs:
                lines.extend(drivers.explain(name, row["after"][name]))
        else:
            lines.append("  unresolved: this DUT package has no RTL debug metadata")
    return "\n".join(lines)
