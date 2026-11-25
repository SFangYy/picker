"""Check Python transition properties against the Yosys model in this DUT package."""
from dataclasses import asdict, dataclass, field
import json
import logging
import tempfile
from pathlib import Path

import z3

from .python_checks import cover, edge_checks


def prove(property_fn, *, backend="z3", depth=None, initial=None, assume=None,
          log_dir=None, executable="FormalMC", sample="across_edge"):
    """Prove a Python DUT property independently of the test runner.

    Z3 defaults to six edges plus induction. log_dir captures failure traces.
    FormalMC VDB performs its own proof and retains its job, logs and native VCD.
    With sample="before_edge", read outputs and inputs before the same rising edge.
    A single inferred asynchronous reset is asserted during initialization.
    """
    root = Path(__file__).parent
    design = json.loads((root / "formal-model.json").read_text())
    resets = design["reset_idle"]
    reset = None
    if len(resets) == 1:
        pin, idle = next(iter(resets.items()))
        reset = pin, 1 - idle
    if backend == "formalmc-vdb" and sample != "across_edge":
        raise ValueError("before_edge sampling is currently available on the Z3 backend")
    checks = edge_checks(property_fn, design["ports"], dut_test=True, sample=sample)
    if backend == "formalmc-vdb":
        from .mc_native import check_native

        if initial is not None or assume is not None or depth is not None:
            raise ValueError("depth, initial and assume are Z3 options")
        if log_dir is not None:
            Path(log_dir).mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(dir=log_dir, prefix="picker-mc-"))
        results = list(check_native(design, checks, reset, directory, executable))
        failures = [r.describe() for r in results if r.status != "proved"]
        if failures:
            raise AssertionError("\n".join(failures))
        return results
    if backend != "z3":
        raise ValueError(f"Unknown proof backend {backend!r}")
    if initial is None and reset:
        def reset_asserted(pins):
            return pins[reset[0]] == reset[1]
        initial = reset_asserted
    model = Formal()
    depth = 6 if depth is None else depth
    results = model._run_checks(checks, depth, initial, assume, prove=True, log_dir=log_dir)
    for result in results:
        if result.status == "unreached":
            raise AssertionError(result.to_json())
    return results


@dataclass
class Result:
    status: str
    name: str
    depth: int
    clock: str
    trace: list = field(default_factory=list)
    reason: str = ""
    reset_idle: dict = field(default_factory=dict)

    def to_json(self):
        return json.dumps(asdict(self), indent=2)

    def replay(self, dut):
        """Drive a fresh Picker DUT and return its observed edge samples."""
        if self.status not in ("fail", "covered") or not self.trace:
            raise ValueError("replay requires a formal counterexample or cover witness")
        clock = dut.xport[self.clock]
        clock.AsImmWrite()
        for name in self.trace[0]["inputs"]:
            dut.xport[name].AsImmWrite()

        def drive(inputs):
            for name, value in inputs.items():
                dut.xport[name].value = value
            dut.RefreshComb()

        def sample(edge, phase, expected_values, compare=True):
            values = {name: dut.xport[name].value for name in expected_values}
            for name, actual in values.items():
                expected = expected_values[name]
                if compare and actual != expected:
                    raise AssertionError(f"edge {edge} {phase}: {name} formal={expected} sim={actual}")
            return values

        observed = []
        if self.reset_idle:
            clock.value = 0
            drive(self.trace[0]["inputs"] | self.reset_idle)
        for row in self.trace:
            clock.value = 0
            dut.RefreshComb()
            observation = {"edge": row["edge"], "inputs": row["inputs"]}
            if "between" in row:
                gap = row["between"]
                drive(gap["inputs"])
                observation["between"] = {"inputs": gap["inputs"], "outputs": sample(
                    row["edge"], "between", gap["outputs"])}
            drive(row["inputs"])
            # Power-up can differ before the first edge. Always check the failure sample.
            compare_before = row["edge"] > 1 or row["edge"] == self.depth
            observation["before"] = sample(row["edge"], "before", row["before"], compare_before)
            clock.value = 1
            dut.RefreshComb()
            observation["after"] = sample(row["edge"], "after", row["after"])
            observed.append(observation)
        return observed


class _Unroll:
    def __init__(self, model, design, depth, initialized, timeout_ms):
        self.solver = z3.Solver()
        if timeout_ms is not None:
            self.solver.set(timeout=timeout_ms)
        top = design["top"]
        self.edges = []
        self.between = {}
        lines = [model]
        previous = None
        clock = design["clock"]
        inputs = [name for name, port in design["ports"].items() if port["direction"] == "input"]

        def sample(state, high=False, hold_inputs_from=None):
            nonlocal previous
            lines.extend([f"(declare-const {state} |{top}_s|)", f"(assert (|{top}_h| {state}))"])
            level = "true" if high else "false"
            lines.append(f"(assert (= (|{top}_n {clock}| {state}) {level}))")
            if previous is not None:
                lines.append(f"(assert (|{top}_t| {previous} {state}))")
            previous = state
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
            if hold_inputs_from is not None:
                for name in inputs:
                    lines.append(f"(assert (= {state}_{name} {hold_inputs_from}_{name}))")
            return frame

        reset_idle = design["reset_idle"]
        if reset_idle and initialized:
            startup = sample("startup")
            for name, value in reset_idle.items():
                self.solver.add(startup[name] == value)

        for index in range(depth):
            if index:
                # Separate clock transitions from input changes, including reset release.
                sample(f"fall_{index}", hold_inputs_from=f"post_{index-1}")
                self.between[index] = sample(f"between_{index}")
            before = sample(f"pre_{index}")
            after = sample(f"post_{index}", high=True, hold_inputs_from=f"pre_{index}")
            self.edges.append((before, after))
        if reset_idle and initialized:
            for name in inputs:
                if name not in reset_idle:
                    self.solver.add(startup[name] == self.edges[0][0][name])
        if initialized:
            first = "startup" if reset_idle else "pre_0"
            lines.append(f"(assert (|{top}_i| {first}))")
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
    def __init__(self, model_dir=None):
        """Load model data from this DUT package or an explicitly supplied model directory."""
        package = Path(__file__).parent if model_dir is None else Path(model_dir)
        self.design = json.loads((package / "formal-model.json").read_text())
        self.model = (package / "model.smt2").read_text()

    def _prefix_constraints(self, unroll, prefix):
        constraints = []
        for index, entry in enumerate(prefix):
            row = []
            for phase, values in entry.items():
                if phase == "inputs":
                    frame = unroll.edges[index][0]
                elif phase == "between" and index > 0:
                    frame = unroll.between[index]
                else:
                    raise ValueError(f"invalid prefix phase {phase!r} on edge {index + 1}")
                for pin, value in values.items():
                    port = self.design["ports"].get(pin)
                    if not port or port["direction"] != "input":
                        raise ValueError(f"invalid prefix input {pin!r}")
                    if not isinstance(value, int) or not 0 <= value < (1 << port["width"]):
                        raise ValueError(f"invalid value for {pin}: {value!r}")
                    row.append(frame[pin] == value)
            constraints.append(row)
        return constraints

    def check(self, name, predicate=None, *, depth, initial=None, assume=None, prove=False,
              timeout_ms=None, prefix=(), on_counterexample=None):
        """Check all edges through depth, optionally followed by k-induction.

        initial(pre) constrains only the first sample. assume(pre) applies to
        every permitted input sample. predicate(pre, post) describes one edge.
        A bounded prefix may set concrete inputs at "inputs" (pre-edge) and
        "between" (low clock before edges 2 and later). Other inputs stay symbolic.
        timeout_ms limits each solver query individually. on_counterexample, if
        supplied, receives the reachable failure and the exact Z3 model that produced it.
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

        if len(prefix) > depth or (prefix and prove):
            raise ValueError("prefix requires a bounded check with depth >= len(prefix)")

        def result(status, edge, **details):
            return Result(status, name, edge, self.design["clock"], reset_idle=self.design["reset_idle"], **details)

        base = _Unroll(self.model, self.design, depth, True, timeout_ms)
        concrete = self._prefix_constraints(base, prefix)
        if initial is not None:
            base.solver.add(_boolean(initial(base.edges[0][0])))
        for edge, (pre, post) in enumerate(base.edges, 1):
            if edge <= len(concrete):
                base.solver.add(*concrete[edge - 1])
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
                model = base.solver.model()
                failure = result("fail", edge, trace=self._trace(base, edge, model))
                if on_counterexample is not None:
                    on_counterexample(failure, model)
                return failure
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

    def check_python(self, fn, *, depth, initial=None, assume=None, prove=False):
        """Check the assert and cover statements of a concrete Python port checker."""
        checks = edge_checks(fn, self.design["ports"])
        return self._run_checks(checks, depth, initial, assume, prove)

    def _run_checks(self, checks, depth, initial, assume, prove, log_dir=None):
        results = []
        reports = []
        for kind, predicate in checks:
            if kind == "assert":
                def record(failure, model):
                    from .trace_log import record_failure
                    Path(log_dir).mkdir(parents=True, exist_ok=True)
                    folder = tempfile.mkdtemp(dir=log_dir, prefix="picker-failure-")
                    reports.append(record_failure(self, predicate, failure, model, folder, "failure", True))

                result = self.check(predicate, depth=depth, initial=initial, assume=assume, prove=prove,
                                    on_counterexample=record if log_dir is not None else None)
            else:
                result = self.cover(predicate, depth=depth, initial=initial, assume=assume)
            logging.getLogger("picker.formal").info("%s %s: %s", kind, result.name, result.status)
            results.append(result)
        failures = [r.to_json() for r in results if r.status in {"fail", "infeasible", "unknown"}]
        if failures:
            raise AssertionError("\n".join(failures + reports))
        return results

    def cover(self, predicate, *, depth, initial=None, assume=None):
        """Find the first reachable edge satisfying predicate within the bound."""
        def misses(before, after):
            return z3.Not(_boolean(predicate(before, after)))

        result = self.check(predicate.__name__, misses, depth=depth, initial=initial, assume=assume)
        if result.status == "fail":
            result.status = "covered"
        elif result.status == "bounded_pass":
            result.status = "unreached"
        return result

    def _trace(self, unroll, depth, model):
        def values(frame, direction):
            return {name: model.eval(value, model_completion=True).as_long()
                    for name, value in frame.items() if self.design["ports"][name]["direction"] == direction}
        trace = []
        for index, (pre, post) in enumerate(unroll.edges[:depth]):
            row = {"edge": index + 1, "inputs": values(pre, "input"),
                   "before": values(pre, "output"), "after": values(post, "output")}
            if index:
                gap = unroll.between[index]
                row["between"] = {"inputs": values(gap, "input"), "outputs": values(gap, "output")}
            trace.append(row)
        return trace
