"""Run one clocked Python scenario with concrete or symbolic input words."""
import json
from pathlib import Path

import z3

from .formal import Formal, Result, _Unroll


class Port:
    def __init__(self, scenario, name):
        self.scenario = scenario
        self.name = name

    @property
    def value(self):
        return self.scenario._read(self.name)

    @value.setter
    def value(self, value):
        self.scenario._write(self.name, value)


class Scenario:
    def __init__(self, mode, native_type, reset, report):
        self.mode = mode
        self.formal = Formal() if mode == "formal" else None
        self.design = json.loads((Path(__file__).parent / "formal-model.json").read_text())
        self._ports = self.design["ports"]
        self._reset = reset
        self._report = report
        self._inputs = {}
        self._edges = []
        self._assumptions = []
        self._unroll = None
        self._on_edge = None
        self.native = None
        for name, port in self._ports.items():
            if port["direction"] == "input":
                self._write(name, self.design["reset_idle"].get(name, 0))
        if reset:
            name, active = reset
            if name not in self._inputs or self._ports[name]["width"] != 1 or active not in (0, 1):
                raise ValueError("picker_reset requires a one-bit input pin and active level 0 or 1")
            if name in self.design["reset_idle"] and active == self.design["reset_idle"][name]:
                raise ValueError("picker_reset contradicts the RTL asynchronous reset polarity")
            self._write(name, 1 - active)
        if mode == "sim":
            self.native = native_type()
            clock = self.native.xport[self.design["clock"]]
            clock.AsImmWrite()
            clock.value = 0
            for name, value in self._inputs.items():
                port = self.native.xport[name]
                port.AsImmWrite()
                port.value = value.as_long()
            self.native.RefreshComb()

    def __getattr__(self, name):
        ports = self.__dict__.get("_ports", {})
        if name in ports:
            return self.port(name)
        raise AttributeError(name)

    def port(self, name):
        if name not in self._ports:
            raise KeyError(f"unknown DUT port {name!r}")
        return Port(self, name)

    def _word(self, name, value):
        width = self._ports[name]["width"]
        if isinstance(value, int) and 0 <= value < 1 << width:
            return z3.BitVecVal(value, width)
        if z3.is_bv(value) and value.size() == width:
            return value
        raise ValueError(f"{name} expects a {width}-bit word")

    def input(self, name, *, sample, symbolic=True):
        if name not in self._inputs:
            raise ValueError(f"{name} is not a DUT input")
        value = self._word(name, sample)
        if not z3.is_bv_value(value):
            raise ValueError("sample must be a concrete word")
        if self.formal and symbolic:
            return z3.FreshConst(value.sort(), name)
        return value

    def _write(self, name, value):
        if self._ports[name]["direction"] != "input":
            raise ValueError(f"cannot drive output {name}")
        self._inputs[name] = self._word(name, value)

    def _read(self, name):
        if name in self._inputs:
            return self._inputs[name]
        if not self._edges:
            raise ValueError("call Step() before sampling an output")
        width = self._ports[name]["width"]
        if self.formal:
            return z3.BitVec(f"post_{len(self._edges)-1}_{name}", width)
        return z3.BitVecVal(self.native.xport[name].value, width)

    def reset(self):
        if self._reset is None:
            raise ValueError("configure the scenario reset input and its active level")
        name, active = self._reset
        self._write(name, active)
        self.Step()
        self._write(name, 1 - active)

    def Step(self, count=1):
        if not isinstance(count, int) or count < 1:
            raise ValueError("Step requires a positive edge count")
        for _ in range(count):
            self._edges.append(self._inputs.copy())
            self._unroll = None
            if self.native is not None:
                clock = self.native.xport[self.design["clock"]]
                clock.value = 0
                self.native.RefreshComb()
                for name, value in self._inputs.items():
                    self.native.xport[name].value = z3.simplify(value).as_long()
                self.native.RefreshComb()
                if self._on_edge is not None:
                    before = self._sample_ports()
                clock.value = 1
                self.native.RefreshComb()
                if self._on_edge is not None:
                    self._on_edge(len(self._edges), before, self._sample_ports())

    def _sample_ports(self):
        return {name: z3.BitVecVal(self.native.xport[name].value, port["width"])
                for name, port in self._ports.items()}

    def verify(self, *, driver, assertions=(), covers=(), depth, initial=None, assume=None, prove=False):
        """Check the same edge predicates on a simulation drive or on freely unrolled RTL."""
        if self._edges or self._assumptions or self._on_edge is not None:
            raise ValueError("verify() needs a fresh scenario; put setup in driver, initial or assume")
        if not isinstance(depth, int) or depth < 1:
            raise ValueError("depth must be a positive integer")
        checks = [("assert", fn) for fn in assertions] + [("cover", fn) for fn in covers]
        if not checks:
            raise ValueError("provide at least one assertion or cover predicate")

        if self.formal:
            results = []
            for kind, fn in checks:
                if kind == "assert":
                    result = self.formal.check(fn, depth=depth, initial=initial, assume=assume, prove=prove)
                else:
                    result = self.formal.cover(fn, depth=depth, initial=initial, assume=assume)
                results.append(result)
        else:
            results = self._monitor_driver(driver, checks, initial, assume)

        failures = []
        for (kind, _), result in zip(checks, results):
            self._report(kind, result)
            if result.status in {"fail", "infeasible", "unknown"}:
                failures.append(result.to_json())
        if failures:
            raise AssertionError("\n".join(failures))
        return results

    def _monitor_driver(self, driver, checks, initial, assume):
        clock = self.design["clock"]
        results = [Result("pass" if kind == "assert" else "miss", fn.__name__, 0, clock)
                   for kind, fn in checks]

        def holds(value):
            if isinstance(value, bool):
                return value
            if z3.is_bool(value):
                value = z3.simplify(value)
                if z3.is_true(value) or z3.is_false(value):
                    return z3.is_true(value)
            raise TypeError("simulation edge predicates must evaluate to a concrete Boolean")

        def observe(edge, before, after):
            if edge == 1 and initial is not None and not holds(initial(before)):
                raise AssertionError("simulation driver violates initial condition on edge 1")
            if assume is not None and not holds(assume(before)):
                raise AssertionError(f"simulation driver violates assumption on edge {edge}")
            for (kind, fn), result in zip(checks, results):
                if result.status in {"fail", "covered"}:
                    continue
                result.depth = edge
                matched = holds(fn(before, after))
                if kind == "assert" and not matched:
                    result.status = "fail"
                    result.reason = f"before={before}, after={after}"
                elif kind == "cover" and matched:
                    result.status = "covered"

        self._on_edge = observe
        try:
            driver(self)
        finally:
            self._on_edge = None
        if not self._edges:
            raise ValueError("simulation driver did not advance the clock")
        return results

    def _model(self):
        if self._unroll is None:
            self._unroll = _Unroll(self.formal.model, self.design, len(self._edges), True, None)
            solver = self._unroll.solver
            for i, drives in enumerate(self._edges):
                before, _ = self._unroll.edges[i]
                for pin, value in drives.items():
                    solver.add(before[pin] == value)
                    if i:
                        solver.add(self._unroll.between[i][pin] == self._edges[i-1][pin])
        return self._unroll

    def _query(self, kind, condition, name):
        if not self._edges and kind != "assume":
            raise ValueError("call Step() before checking a sampled property")
        if isinstance(condition, bool):
            condition = z3.BoolVal(condition)
        if not z3.is_bool(condition):
            raise TypeError("expected a Boolean condition")
        edge = len(self._edges)
        trace = []
        if self.formal:
            # An assumption on a new input can precede the first clock edge.
            model = self._model() if edge else None
            solver = model.solver if model else z3.Solver()
            target = z3.Not(condition) if kind == "assert" else condition
            answer = solver.check(*self._assumptions, target)
            if answer == z3.unknown:
                raise RuntimeError(f"{name}: {solver.reason_unknown()}")
            hit = answer == z3.sat
            if kind == "assume" and hit:
                self._assumptions.append(condition)
            if kind != "assume" and hit:
                trace = self.formal._trace(model, edge, solver.model())
            if kind != "assume" and not hit:
                feasible = solver.check(*self._assumptions)
                if feasible != z3.sat:
                    raise AssertionError(f"{name}: scenario feasibility is {feasible}")
            status = {"assert": ("fail" if hit else "bounded_pass"),
                      "cover": ("covered" if hit else "unreached"),
                      "assume": ("accepted" if hit else "infeasible")}[kind]
        else:
            concrete = z3.simplify(condition)
            if not (z3.is_true(concrete) or z3.is_false(concrete)):
                raise ValueError("simulation requires a concrete expression")
            holds = z3.is_true(concrete)
            status = {"assert": ("pass" if holds else "fail"),
                      "cover": ("covered" if holds else "miss"),
                      "assume": ("accepted" if holds else "infeasible")}[kind]
        result = Result(status, name, edge, self.design["clock"], trace, reset_idle=self.design["reset_idle"])
        self._report(kind, result)
        if status in ("fail", "infeasible"):
            raise AssertionError(result.to_json())
        return result

    def assume(self, condition, name="assumption"):
        return self._query("assume", condition, name)

    def assert_(self, condition, name="assertion"):
        return self._query("assert", condition, name)

    expect = assert_

    def cover(self, condition, name="cover"):
        return self._query("cover", condition, name)
