"""Check Python transition properties against the Yosys model in this DUT package."""
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path

import z3


@dataclass
class Result:
    status: str
    name: str
    depth: int
    clock: str
    trace: list = field(default_factory=list)
    reason: str = ""

    def to_json(self):
        return json.dumps(asdict(self), indent=2)

    def replay(self, dut):
        """Drive a fresh Picker DUT and return its observed edge samples."""
        if self.status != "fail":
            raise ValueError("replay requires a reachable counterexample")
        dut.InitClock(self.clock)
        for name in self.trace[0]["inputs"]:
            dut.xport[name].AsImmWrite()
        observed = []
        for row in self.trace:
            for name, value in row["inputs"].items():
                dut.xport[name].value = value
            dut.RefreshComb()
            before = {name: dut.xport[name].value for name in row["before"]}
            dut.Step(1)
            after = {name: dut.xport[name].value for name in row["after"]}
            # Before the first reset, formal can choose a different power-up state.
            phases = {"after": after}
            if row["edge"] > 1 or row["edge"] == self.depth:
                phases["before"] = before
            for phase, sample in phases.items():
                for name, actual in sample.items():
                    expected = row[phase][name]
                    if actual != expected:
                        raise AssertionError(f"edge {row['edge']} {phase}: {name} formal={expected} sim={actual}")
            observed.append({"edge": row["edge"], "inputs": row["inputs"], "before": before, "after": after})
        return observed


class _Unroll:
    def __init__(self, model, design, depth, initialized, timeout_ms):
        self.solver = z3.Solver()
        if timeout_ms is not None:
            self.solver.set(timeout=timeout_ms)
        top = design["top"]
        self.edges = []
        lines = [model]
        for index in range(depth):
            frames = []
            for phase in ("pre", "post"):
                state = f"{phase}_{index}"
                lines.extend([f"(declare-const {state} |{top}_s|)", f"(assert (|{top}_h| {state}))"])
                frame = {}
                for name, port in design["ports"].items():
                    width = port["width"]
                    symbol = f"{state}_{name}"
                    expression = f"(|{top}_n {name}| {state})"
                    if width == 1:
                        expression = f"(ite {expression} #b1 #b0)"
                    lines.extend([f"(declare-const {symbol} (_ BitVec {width}))",
                                  f"(assert (= {symbol} {expression}))"])
                    frame[name] = z3.BitVec(symbol, width)
                frames.append(frame)
            self.edges.append(frames)
            # Two successors of the same pre-state have identical register updates.
            # post samples stable inputs; next pre allows the next input vector.
            lines.append(f"(assert (|{top}_t| pre_{index} post_{index}))")
            for name, port in design["ports"].items():
                if port["direction"] == "input":
                    lines.append(f"(assert (= pre_{index}_{name} post_{index}_{name}))")
            if index:
                lines.append(f"(assert (|{top}_t| pre_{index-1} pre_{index}))")
        if initialized:
            lines.append(f"(assert (|{top}_i| pre_0))")
        self.solver.from_string("\n".join(lines))


def _boolean(value):
    if not z3.is_bool(value):
        raise TypeError("property and constraint callbacks must return a symbolic Z3 Boolean")
    return value


def when(*conditions, expect):
    """Require expect on edges where all conditions hold, in formal or simulation."""
    if not conditions:
        raise ValueError("when() needs at least one condition")
    terms = (*conditions, expect)
    if all(isinstance(term, bool) for term in terms):
        return not all(conditions) or expect
    if not all(isinstance(term, bool) or z3.is_bool(term) for term in terms):
        raise TypeError("use Boolean comparisons in when(), for example before['rst'] == 0")
    return z3.Implies(z3.And(*conditions), expect)


class Formal:
    def __init__(self):
        package = Path(__file__).parent
        self.design = json.loads((package / "formal-model.json").read_text())
        self.model = (package / "model.smt2").read_text()

    def check(self, name, predicate=None, *, depth, initial=None, assume=None, prove=False, timeout_ms=None):
        """Check all edges through depth, optionally followed by k-induction.

        initial(pre) constrains only the first sample. assume(pre) applies to
        every permitted input sample. predicate(pre, post) describes one edge.
        timeout_ms limits each solver query individually.
        """
        if predicate is None:
            predicate = name
            if not callable(predicate) or not hasattr(predicate, "__name__"):
                raise TypeError("pass a named property function, or a name and a predicate")
            name = predicate.__name__
        if not isinstance(depth, int) or depth < 1:
            raise ValueError("depth must be a positive integer")
        if timeout_ms is not None and (not isinstance(timeout_ms, int) or timeout_ms < 1):
            raise ValueError("timeout_ms must be a positive integer")

        def result(status, edge, **details):
            return Result(status, name, edge, self.design["clock"], **details)

        base = _Unroll(self.model, self.design, depth, True, timeout_ms)
        if initial is not None:
            base.solver.add(_boolean(initial(base.edges[0][0])))
        for edge, (pre, post) in enumerate(base.edges, 1):
            if assume is not None:
                base.solver.add(_boolean(assume(pre)))
            feasible = base.solver.check()
            if feasible == z3.unknown:
                return result("unknown", edge, reason=base.solver.reason_unknown())
            if feasible == z3.unsat:
                return result("infeasible", edge, reason="no legal prefix reaches this edge")
            violation = base.solver.check(z3.Not(_boolean(predicate(pre, post))))
            if violation == z3.unknown:
                return result("unknown", edge, reason=base.solver.reason_unknown())
            if violation == z3.sat:
                return result("fail", edge, trace=self._trace(base, edge, base.solver.model()))
        if not prove:
            return result("bounded_pass", depth)

        step = _Unroll(self.model, self.design, depth + 1, False, timeout_ms)
        for index, (pre, post) in enumerate(step.edges):
            if assume is not None:
                step.solver.add(_boolean(assume(pre)))
            holds = _boolean(predicate(pre, post))
            step.solver.add(holds if index < depth else z3.Not(holds))
        answer = step.solver.check()
        if answer == z3.unsat:
            return result("proved", depth)
        reason = step.solver.reason_unknown() if answer == z3.unknown else "induction step has a counterexample from an arbitrary state"
        return result("unknown", depth, reason=reason)

    def _trace(self, unroll, depth, model):
        def values(frame, direction):
            return {name: model.eval(value, model_completion=True).as_long()
                    for name, value in frame.items() if self.design["ports"][name]["direction"] == direction}
        return [{"edge": edge, "inputs": values(pre, "input"),
                 "before": values(pre, "output"), "after": values(post, "output")}
                for edge, (pre, post) in enumerate(unroll.edges[:depth], 1)]
