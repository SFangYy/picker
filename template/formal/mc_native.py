"""Lower a Picker edge assertion into native FormalMC gates and run the named goal."""

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from functools import lru_cache

import z3

from .mc_replay import write_replay
from .mc_vdb import NativeDesign


def assertion_nodes(db, design, predicate, current_edge=False, reset_partition=None):
    """Bit-blast only the expression; all reachability and proof work belongs to MC."""
    leaves = {}
    observed = {}
    ports = {}
    for name in predicate.ports:
        bits = []
        observed[name] = [None] * len(db.ports[name])
        for i, net in enumerate(db.ports[name]):
            atom = z3.FreshBool("picker_bit")
            leaves[atom.get_id()] = (name, i, net)
            bits.append(z3.If(atom, z3.BitVecVal(1, 1), z3.BitVecVal(0, 1)))
        ports[name] = bits[0] if len(bits) == 1 else z3.Concat(*reversed(bits))
    # The shared parser resolves all local reads in the test when calling the
    # predicate, including those only used by another assertion.
    for name, port in design["ports"].items():
        if name not in ports:
            ports[name] = z3.BitVecVal(0, port["width"])
    goal = z3.Goal()
    goal.add(predicate(ports, ports))
    formula = z3.Then("simplify", "bit-blast", "simplify")(goal).as_expr()
    nodes = []
    (clk,) = db.ports[design["clock"]]

    @lru_cache(None)
    def gate(op, *inputs):
        # A small design may contain only multiplexers and flops. Express
        # Boolean operators using that existing native basis when available.
        if op not in db.types and "mux" in db.types:
            if op == "not":
                return gate("mux", rail("one"), rail("zero"), inputs[0])
            if op == "and":
                return gate("mux", rail("zero"), inputs[1], inputs[0])
            if op == "or":
                return gate("mux", inputs[1], rail("one"), inputs[0])
        nodes.append((op, inputs))
        return -len(nodes)

    def rail(label):
        if label in db.constants:
            return db.constants[label]
        if label in db.types:
            return gate(label)
        other = "one" if label == "zero" else "zero"
        if "not" in db.types and other in db.constants:
            return gate("not", db.constants[other])
        raise ValueError(f"VDB has no {label} constant rail")

    # MC samples the assertion before the edge. For async designs, compute
    # the value just after this same edge from the original data/reset pins.
    # Retain the original MC flops for all history between edges.
    drivers = {}
    inputs = set()
    if current_edge:
        inputs = {bit for name, desc in design["ports"].items() if desc["direction"] == "input"
                  for bit in db.ports[name]}
        operations = {view: op for op, (view, _) in db.types.items()}
        for _, _, view, conns in db.cells:
            if view in operations:
                out = conns[-1][1]
                if out in drivers:
                    raise ValueError("Multiple native drivers for an observed bit")
                drivers[out] = operations[view], tuple(net for _, net in conns[:-1])

    @lru_cache(None)
    def after(net):
        if net in inputs or net in db.constants.values():
            return net
        if net not in drivers:
            raise ValueError("Unsupported native driver in the post-edge observation cone")
        op, args = drivers[net]
        if op in {"zero", "one"}:
            return net
        if op == "dff":
            data, clock, aset, clear = args
            if clock != clk:
                raise ValueError("Post-edge observation requires the package clock")
            # The native primitive orders active-high async SET before CLEAR.
            # Yosys export accepts flops with a single async control per bit.
            set_unused = drivers.get(aset, (None,))[0] == "zero"
            clear_unused = drivers.get(clear, (None,))[0] == "zero"
            if set_unused and clear_unused:
                return data
            if set_unused:
                return gate("and", data, gate("not", clear))
            if clear_unused:
                return gate("or", data, aset)
            raise ValueError("Unsupported concurrent set and clear on a native flop")
        if op in {"and", "or", "not", "mux"}:
            return gate(op, *(after(arg) for arg in args))
        raise ValueError(f"Unsupported post-edge primitive {op}")

    @lru_cache(None)
    def lower(expr):
        if expr.get_id() in leaves:
            name, i, net = leaves[expr.get_id()]
            direction = design["ports"][name]["direction"]
            if current_edge:
                sample = net if direction == "input" else after(net)
                if sample < 0:
                    observed[name][i] = f"picker_net_{-sample - 1}"
                return sample
            return (
                gate("dff", net, clk, rail("zero"), rail("zero"))
                if direction == "input"
                else net
            )
        if z3.is_true(expr):
            return rail("one")
        if z3.is_false(expr):
            return rail("zero")
        args = [lower(child) for child in expr.children()]
        if z3.is_not(expr):
            return gate("not", args[0])
        if z3.is_or(expr) or z3.is_and(expr):
            op = "or" if z3.is_or(expr) else "and"
            while len(args) > 1:
                args = [
                    gate(op, args[i], args[i + 1]) for i in range(0, len(args) - 1, 2)
                ] + (args[-1:] if len(args) % 2 else [])
            return args[0]
        if z3.is_eq(expr) or expr.decl().kind() == z3.Z3_OP_XOR:
            left, right = args
            diff = gate(
                "or",
                gate("and", left, gate("not", right)),
                gate("and", gate("not", left), right),
            )
            return gate("not", diff) if z3.is_eq(expr) else diff
        if z3.is_app_of(expr, z3.Z3_OP_ITE):
            cond, yes, no = args
            return gate(
                "or", gate("and", cond, yes), gate("and", gate("not", cond), no)
            )
        raise ValueError(f"Unsupported native property operator {expr.decl()}")

    ok = lower(formula)
    if reset_partition is not None:
        rst, level = reset_partition
        mid = gate("dff", db.ports[rst][0], gate("not", clk), rail("zero"), rail("zero"))
        # Partition on both possible falling-edge reset samples. A real
        # falling-edge dependency keeps MC from collapsing the clock domain
        # to a single-edge model and losing reachable between-edge pulses.
        outside = gate("not", mid) if level else mid
        ok = gate("or", outside, ok)
    gate("assert", gate("at", gate("posedge", clk), ok))
    return nodes, observed


def invoke(folder, executable, script, work):
    (folder / "run.tcl").write_text(script + "exit\n")
    if work == "export":
        shutil.copyfile(folder / "run.tcl", folder / "export.tcl")
    log = folder / (work + ".log")
    with log.open("w") as out:
        proc = subprocess.run(
            [executable, "-f", "run.tcl", "-override", "-work_dir", work],
            check=False,
            cwd=folder,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    primary = folder / work / "avis.log"
    report = (primary if primary.is_file() else log).read_text(errors="replace")
    if proc.returncode or re.search(r"^Error(?:-|:)", report, re.MULTILINE):
        raise RuntimeError(f"FormalMC {work} failed (exit {proc.returncode}): {log}")
    if not re.search(r"FormalMc version 2025\.12_cea6c741\b", report):
        raise ValueError(f"Unrecognized FormalMC native VDB version: {log}")
    return report


def run_native(package, folder, design, reset, kind, predicate, executable):
    if kind != "assert":
        raise ValueError("The native VDB backend currently accepts assert goals only")
    debug = package / "formal-debug"
    data = json.loads((debug / "design.json").read_text())
    mod = data["modules"][design["top"]]
    registered = {bit for cell in mod["cells"].values() if cell["type"] == "$dff"
                  for bit in cell["connections"]["Q"]}
    use_observations = bool(design["reset_idle"]) or any(
        mod["ports"][name]["direction"] == "output" and
        any(bit not in registered and bit not in ("0", "1") for bit in mod["ports"][name]["bits"])
        for name in predicate.ports)
    if len(design["reset_idle"]) > 1:
        raise ValueError("Native VDB clock-phase sampling supports one asynchronous reset")
    folder.mkdir()
    shutil.copyfile(debug / "design.sv", folder / "design.sv")
    top = design["top"]
    baseline = invoke(
        folder,
        executable,
        f"read_design -sysv -top {top} -write_vdb base.vdb design.sv\nshow_prop -all -summary\n",
        "export",
    )
    if not re.search(
        r"^\s*Asserts \(T/F/U/I/Total\):\s+0/0/0/0/0\s*$", baseline, re.MULTILINE
    ):
        raise ValueError(f"Expected a zero-assertion VDB: {folder / 'export.log'}")
    db = NativeDesign((folder / "base.vdb").read_bytes(), design)
    async_pin = next(iter(design["reset_idle"]), None)
    partitions = [(async_pin, 0), (async_pin, 1)] if async_pin else [None]
    outcomes = []
    witness = None
    for partition in partitions:
        job = folder
        if partition is not None:
            job = folder / f"falling-reset-{partition[1]}"
            job.mkdir()
            shutil.copyfile(folder / "design.sv", job / "design.sv")
        status = _query(db, job, design, reset, predicate, executable, use_observations, partition)
        outcomes.append(dict(partition=partition, status=status))
        if status == "fail":
            wave = job / "work/avis/picker_goal/picker_goal.vcd"
            if wave.is_file():
                witness = str(wave.relative_to(folder))
            break
    status = ("fail" if outcomes[-1]["status"] == "fail" else
              "proved" if all(o["status"] == "proved" for o in outcomes) else "unknown")
    report = dict(status=status, assertion=predicate.expression, source=predicate.location,
                  checks=outcomes, counterexample=witness)
    if witness:
        try:
            write_replay(folder / "replay.py", folder / witness, __package__, design, reset, predicate)
            report["replay_script"] = "replay.py"
        except (ValueError, OSError) as error:
            report["replay_unavailable"] = str(error)
    (folder / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    return status


def _query(db, folder, design, reset, predicate, executable, current_edge, partition):
    top = design["top"]
    nodes, observed = assertion_nodes(db, design, predicate, current_edge, partition)
    goal = "picker_goal"
    (folder / "query.vdb").write_bytes(db.write(nodes, goal))
    (folder / "binding.json").write_text(
        json.dumps(
            {
                "assertion": predicate.expression,
                "source": predicate.location,
                "clock": design["clock"],
                "edge_observation_nets_lsb_first": observed,
                "falling_reset_partition": partition,
                "sampling": "current_edge" if current_edge else "registered_output_and_sampled_input",
                "ports_lsb_first": {n: db.ports[n] for n in predicate.ports},
                "native_cells": {
                    op: sum(kind == op for kind, _ in nodes)
                    for op in sorted({kind for kind, _ in nodes})
                },
            },
            indent=2,
        )
        + "\n"
    )
    init = (
        f"def_rst {reset[0]} -value {reset[1]}\n"
        if reset
        else "set_opt -auto_reset off\n"
    )
    inputs = [n for n, port in design["ports"].items() if port["direction"] == "input"]
    script = (
        f"read_design -format vdb -top {top} query.vdb\ndef_clk {design['clock']}\n"
        + init
        + "watch -net {"
        + " ".join(dict.fromkeys([design["clock"], *inputs, *predicate.ports,
                                 *(net for bits in observed.values() for net in bits if net)]))
        + "}\nset_opt -time 60\nprove\nshow_prop -all -summary\n"
    )
    result = invoke(folder, executable, script, "work")
    rows = re.findall(r"^\s*\d+\s+picker_goal\s*:\s*(\w+)", result, re.MULTILINE)
    if len(rows) != 1 or not re.search(
        r"^\s*assertions\s*:\s*1\s*$", result, re.MULTILINE
    ):
        raise RuntimeError(
            f"Expected a single MC result for {goal}: {folder / 'work.log'}"
        )
    clock_modes = ("single clock but on both edges", "multiple or generated clocks")
    if partition is not None and rows[0] in {"Pass", "TrivT"}:
        if not any(f"verification session has {mode}" in result for mode in clock_modes):
            return "unknown"
    return {"Pass": "proved", "TrivT": "proved", "Fail": "fail", "TrivF": "fail"}.get(
        rows[0], "unknown"
    )


@dataclass
class NativeResult:
    status: str
    name: str
    directory: Path

    def describe(self):
        text = f"{self.name}: {self.status} (FormalMC VDB: {self.directory})"
        report = json.loads((self.directory / "result.json").read_text())
        if report["counterexample"]:
            text += f"\nCounterexample: {self.directory / report['counterexample']}"
        if "replay_script" in report:
            text += f"\nPython replay: {self.directory / report['replay_script']}"
        if "replay_unavailable" in report:
            text += f"\nReplay unavailable: {report['replay_unavailable']}"
        return text


def check_native(design, checks, reset, directory, executable):
    """Keep the MC job and its logs in the caller's unique run directory."""
    root = Path(__file__).parent
    for index, (kind, predicate) in enumerate(checks, 1):
        folder = directory / f"formalmc-vdb-{index}"
        status = run_native(root, folder, design, reset, kind, predicate, executable)
        yield NativeResult(status, predicate.__name__, folder)
