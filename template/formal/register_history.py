"""Reconstruct single-clock writes from guarded NBA sites and edge samples."""
import operator
import re

from .register_index import build_index

BINARY = {
    "LogicalAnd": lambda a, b: bool(a) and bool(b),
    "LogicalOr": lambda a, b: bool(a) or bool(b),
    "Equality": operator.eq, "BinaryXor": operator.xor, "BinaryAnd": operator.and_,
    "BinaryOr": operator.or_, "Add": operator.add, "Subtract": operator.sub,
}


def evaluate(expr, read, operands):
    op = expr["op"]
    if op == "pin":
        value = operands[expr["name"]] = read(expr["name"])
    elif op == "literal":
        value = expr["value"]
    else:
        args = [evaluate(x, read, operands) for x in expr["args"]]
        if op == "width":
            value = args[0]
        elif op == "LogicalNot":
            value = not args[0]
        elif op == "BitwiseNot":
            value = ~args[0]
        else:
            value = BINARY[op](*args)
    return int(value) % (1 << expr["width"])


class WaveSamples:
    def __init__(self, path, top, clock, checkpoint):
        from pywellen import Waveform
        self.wave = Waveform(str(path))
        scopes = {}
        for var in self.wave.all_vars():
            scope, _, name = var.full_name.rpartition(".")
            if scope.rsplit(".", 1)[-1] == top:
                scopes.setdefault(scope, {})[re.sub(r"\[.*\]$", "", name).strip()] = var
        if len(scopes) != 1:
            raise ValueError("cannot identify a single DUT scope and bound clock")
        self.vars = next(iter(scopes.values()))
        self.signals = {}
        self.edges = []
        prev = None
        for t, v in self.signal(clock):
            if prev == 0 and v == 1:
                self.edges.append(t)
            prev = v
        if len(self.edges) < checkpoint:
            raise ValueError("incomplete clock history")

    def signal(self, name):
        if name not in self.vars:
            raise ValueError(f"signal not captured: {name}")
        if name not in self.signals:
            self.signals[name] = self.vars[name].signal
        return self.signals[name]

    def value(self, name, edge, before=False):
        if not 1 <= edge <= len(self.edges):
            raise ValueError("outside sampled history")
        tick = self.edges[edge - 1]
        value = self.signal(name).value_at(tick - int(before))
        if type(value) is not int:
            raise ValueError(f"{name} unknown at step {edge}")
        return value


class WriteHistory:
    def __init__(self, path, top, clock, read):
        self.regs, self.aliases, self.inputs = build_index(path, top)
        self.path = str(path)
        self.clock = clock
        self.value = read

    def selected(self, register, edge):
        read = lambda n: self.value(n, edge, before=True)
        chosen = None
        # Source order implements priority of multiple NBAs to this variable in one process.
        for site in self.regs[register]:
            if site["clock"] != self.clock:
                raise ValueError("RTL clock differs from the bound clock")
            guards = []
            for guard in site["guards"]:
                operands = {}
                observed = bool(evaluate(guard["expr"], read, operands))
                if observed != guard["take"]:
                    break
                guards.append(dict(expr=guard["text"], value=observed, operands=operands))
            else:
                chosen = site, guards
        return chosen

    def walk(self, name, until, seen):
        if (name, until) in seen:
            return
        seen.add((name, until))
        if name in self.aliases:
            rhs, line = self.aliases[name]
            yield dict(event="alias", signal=name, rhs=rhs, line=line, file=self.path)
            yield from self.walk(rhs, until, seen)
            return
        if name not in self.regs:
            if name not in self.inputs:
                yield dict(event="unresolved", signal=name, reason="no supported driver")
            return
        for edge in range(until, 0, -1):
            chosen = self.selected(name, edge)
            before = self.value(name, edge, True)
            after = self.value(name, edge)
            if chosen is None:
                if before != after:
                    raise ValueError(f"{name} changed without an indexed write at {edge}")
                continue
            site, guards = chosen
            operands = {}
            result = evaluate(site["rhs"], lambda n: self.value(n, edge, True), operands)
            if after != result:
                raise ValueError(f"{name} post-edge value disagrees with the selected RHS at {edge}")
            yield dict(event="register_write", register=name, search_through_step=until,
                       write_step=edge, clock=self.clock,
                       file=self.path, line=site["line"], assignment=site["statement"],
                       guards=guards, pre_edge_rhs_operands=operands, rhs=result,
                       before=before, after=after, value_changed=before != after,
                       evidence="RTL branch reconstruction; RHS checked against post-edge value")
            for dep in operands:
                # All RHS values are from before this NBA edge, even if dep is written on the same edge.
                yield from self.walk(dep, edge - 1, seen)
            return
        yield dict(event="unresolved", signal=name, reason="no earlier indexed write in the trace")


def explain_reads(package, top, clock, samples, edge, reads):
    events = []
    try:
        history = WriteHistory(package / "formal-debug" / "design.sv", top, clock, samples)
        seen = set()
        for name, step, value in reads:
            if samples(name, step) != value:
                raise ValueError(f"checkpoint sample disagrees with post-edge {name} at {step}")
            events.append(dict(event="observation", port=name, sample_step=step,
                               sample_value=value, phase="after", checkpoint_step=edge, checkpoint_value=samples(name, edge)))
            events.extend(history.walk(name, step, seen))
    except (ImportError, OSError, ValueError, KeyError, RuntimeError) as exc:
        events.append(dict(event="unresolved", reason=str(exc)))
    return events


def model_samples(smt, top, model):
    """Expand Yosys's named wire accessors and evaluate them in the failing Z3 model."""
    import z3

    names = sorted(set(re.findall(r"^; yosys-smt2-(?:wire|register|input|output) ([A-Za-z_][A-Za-z0-9_$]*) \d+$",
                                  smt, re.MULTILINE)))
    state = "|picker.history.state|"
    declarations = [smt, f"(declare-const {state} |{top}_s|)"]
    for name in names:
        access = f"(|{top}_n {name}| {state})"
        declarations.append(f"(assert (= {access} {access}))")
    terms = z3.parse_smt2_string("\n".join(declarations))
    accessors = {name: term.arg(0) for name, term in zip(names, terms)}
    sort = z3.DeclareSort(f"{top}_s")
    probe = z3.Const("picker.history.state", sort)

    def value(name, edge, before=False):
        if name not in accessors:
            raise ValueError(f"{name} has no named Yosys model accessor")
        phase = "pre" if before else "post"
        actual = z3.Const(f"{phase}_{edge - 1}", sort)
        expr = z3.substitute(accessors[name], (probe, actual))
        result = model.eval(expr)
        if z3.is_true(result) or z3.is_false(result):
            return int(z3.is_true(result))
        if z3.is_bv_value(result):
            return result.as_long()
        raise ValueError(f"{name} is undetermined at {phase} edge {edge}")

    return value
