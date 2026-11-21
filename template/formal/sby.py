"""Submit Python edge checks as Yosys netlist cells to standard SBY engines."""
from copy import deepcopy
from functools import reduce
import json

import z3


class _Netlist:
    def __init__(self, module):
        self.module = module
        self.cells = module["cells"]
        bits = [entry["bits"] for entry in (*module["netnames"].values(), *module["ports"].values())]
        bits.extend(conn for cell in self.cells.values() for conn in cell["connections"].values())
        self.next_bit = 1 + max(b for group in bits for b in group if isinstance(b, int))
        self.drivers = {}
        self.after_bits = {}
        for cell in self.cells.values():
            for port, direction in cell["port_directions"].items():
                if direction == "output":
                    for bit in cell["connections"][port]:
                        if isinstance(bit, int):
                            self.drivers[bit] = cell
        self.serial = 0

    def new_bit(self):
        bit = self.next_bit
        self.next_bit += 1
        return bit

    def add_cell(self, cell):
        while True:
            name = f"$picker$sby${self.serial}"
            self.serial += 1
            if name not in self.cells:
                self.cells[name] = cell
                return

    def after(self, bit):
        """Value immediately following this rising edge, with the sampled inputs held."""
        if not isinstance(bit, int):
            return bit
        if bit in self.after_bits:
            return self.after_bits[bit]
        driver = self.drivers.get(bit)
        if driver is None:
            return bit
        conns = driver["connections"]
        if driver["type"] == "$dff":
            # D is evaluated in the original pre-edge circuit, including old Qs.
            for q, d in zip(conns["Q"], conns["D"]):
                self.after_bits[q] = d
        else:
            # Only clone combinational logic between observed outputs and flops.
            clone = deepcopy(driver)
            for pin, direction in driver["port_directions"].items():
                if direction == "output":
                    clone["connections"][pin] = [self.new_bit() for _ in conns[pin]]
                    self.after_bits.update(zip(conns[pin], clone["connections"][pin]))
            for pin, direction in driver["port_directions"].items():
                if direction == "input":
                    clone["connections"][pin] = [self.after(b) for b in conns[pin]]
            self.add_cell(clone)
        return self.after_bits[bit]

    def cell(self, kind, inputs, output=False, attributes=None):
        conns = {name: [bit] for name, bit in inputs.items()}
        directions = dict.fromkeys(conns, "input")
        if output:
            bit = self.new_bit()
            conns["Y"] = [bit]
            directions["Y"] = "output"
        self.add_cell(dict(type=kind, parameters={}, attributes=attributes or {},
                           port_directions=directions, connections=conns, hide_name=1))
        if output:
            return bit

    def predicate_bit(self, predicate, ports):
        vectors = {n: z3.BitVec(n, p["width"]) for n, p in ports.items()}
        condition = predicate(vectors, vectors)
        leaves, substitutions = {}, []
        for vector in z3.z3util.get_vars(condition):
            name = str(vector.decl().name())
            bits = self.module["ports"][name]["bits"]
            if ports[name]["direction"] == "output":
                bits = [self.after(b) for b in bits]
                # A native SBY frame shows pre-edge Q. Keep the actual Python
                # observation alongside it, including in the last witness frame.
                alias = f"picker_after_{name}"
                while alias in self.module["netnames"] or alias in self.cells:
                    alias += "_"
                self.module["netnames"][alias] = dict(hide_name=0, bits=bits, attributes={"keep": "1"})
            terms = []
            for bit in reversed(bits):
                if bit in ("0", "1"):
                    terms.append(z3.BitVecVal(int(bit), 1))
                elif isinstance(bit, int):
                    signal = z3.Bool(f"picker_net_{bit}")
                    leaves[signal.get_id()] = bit
                    terms.append(z3.If(signal, z3.BitVecVal(1, 1), z3.BitVecVal(0, 1)))
                else:
                    raise ValueError(f"cannot sample an undefined bit of {name} in a Python formal property")
            substitutions.append((vector, terms[0] if len(terms) == 1 else z3.Concat(*terms)))
        # Bit-blast at the exact widths chosen by the Python expression frontend.
        expr = z3.simplify(z3.substitute(condition, *substitutions))
        logic = z3.Tactic("bit-blast")(expr).as_expr()
        return self._bool_gate(logic, leaves)

    def _bool_gate(self, expr, cache):
        key = expr.get_id()
        if key in cache:
            return cache[key]
        if z3.is_true(expr) or z3.is_false(expr):
            return "1" if z3.is_true(expr) else "0"
        args = [self._bool_gate(child, cache) for child in expr.children()]
        op = expr.decl().kind()
        if op == z3.Z3_OP_NOT:
            result = self.cell("$_NOT_", {"A": args[0]}, True)
        elif op == z3.Z3_OP_ITE:
            result = self.cell("$_MUX_", {"A": args[2], "B": args[1], "S": args[0]}, True)
        else:
            gates = {z3.Z3_OP_AND: "$_AND_", z3.Z3_OP_OR: "$_OR_", z3.Z3_OP_XOR: "$_XOR_",
                     z3.Z3_OP_EQ: "$_XNOR_"}
            if op not in gates:
                raise ValueError(f"unsupported bit-blasted operator: {expr.decl().name()}")
            result = reduce(lambda a, b: self.cell(gates[op], {"A": a, "B": b}, True), args)
        cache[key] = result
        return result


def write_job(package, job, design, reset, depth, kind, predicate, mode, engines):
    if design["reset_idle"]:
        raise ValueError("Python-to-SBY sampling currently supports synchronous resets only")
    top = design["top"]
    data = json.loads((package / "formal-debug" / "design.json").read_text())
    module = data["modules"][top]
    netlist = _Netlist(module)
    if reset:
        name, active = reset
        pin = module["ports"][name]["bits"][0]
        if not active:
            pin = netlist.cell("$_NOT_", {"A": pin}, True)
        initial = netlist.cell("$initstate", {}, True)
        netlist.cell("$assume", {"A": pin, "EN": initial})
    bit = netlist.predicate_bit(predicate, design["ports"])
    loc = getattr(predicate, "location", None)
    netlist.cell("$" + kind, {"A": bit, "EN": "1"}, attributes={"src": loc} if loc else {})
    job.mkdir()
    (job / "design.json").write_text(json.dumps(data))
    # Use the same installed SMT solver to expand ABC/AIG counterexamples to VCD.
    witness_option = "aigsmt z3\n" if mode in ("bmc", "prove") else ""
    (job / "job.sby").write_text(
        f"[options]\nmode {mode}\ndepth {depth}\n{witness_option}\n[engines]\n" + "\n".join(engines) +
        f"\n\n[script]\nread_json design.json\nprep -top {top}\n\n[files]\ndesign.json\n")
