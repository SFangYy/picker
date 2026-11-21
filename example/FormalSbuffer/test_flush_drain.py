"""Check one reachable Sbuffer drain on the complete exported DUT, then compare the two witnesses."""
import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest
import z3
import Sbuffer
from Sbuffer import DUTSbuffer

PACKAGE = Path(Sbuffer.__file__).parent
STORES = [(0x1000, 0x123456789abcdef0), (0x2040, 0xfeedbeef87654321), (0x3080, 0xa55a33ccdeadbeef)]
OUTPUTS = ("io_in_0_ready", "io_flush_empty", "io_dcache_req_valid", "io_dcache_req_bits_addr",
           "io_dcache_req_bits_mask", "io_dcache_req_bits_data", "io_dcache_req_bits_id")
WORD_MASK = (1 << 64) - 1


class VerilatorEdges:
    def __init__(self, dut, inputs):
        self.dut = dut
        dut.clock.AsImmWrite()
        for name in inputs:
            getattr(dut, name).AsImmWrite()

    def advance(self, clock, inputs, observe=False):
        self.dut.clock.value = clock
        for name, value in inputs.items():
            getattr(self.dut, name).value = value
        self.dut.RefreshComb()
        if observe:
            return {name: getattr(self.dut, name).value for name in OUTPUTS}


class FormalEdges:
    def __init__(self, smt, inputs):
        width = int(re.search(r"\(define-sort \|Sbuffer_s\| \(\) \(_ BitVec (\d+)\)\)", smt)[1])
        self.pre, self.next = z3.BitVecs("drain_source drain_target", width)
        lines = [smt, "(declare-const drain_source |Sbuffer_s|)", "(declare-const drain_target |Sbuffer_s|)",
                 "(assert (|Sbuffer_i| drain_target))", "(assert (|Sbuffer_h| drain_target))",
                 "(assert (|Sbuffer_t| drain_source drain_target))"]
        names = ["clock", *inputs, *OUTPUTS]
        for name in names:
            accessor = f"(|Sbuffer_n {name}| drain_target)"
            lines.append(f"(assert (= {accessor} {accessor}))")
        formulas = list(z3.parse_smt2_string("\n".join(lines)))
        self.init, self.hierarchy, self.transition = formulas[:3]
        self.pins = {name: eq.arg(0) for name, eq in zip(names, formulas[3:], strict=True)}
        self.state = None
        self.steps = 0

    def advance(self, clock, inputs, observe=False):
        solver = z3.Solver()
        solver.set(timeout=30000)
        solver.add(self.hierarchy)
        if self.state is None:
            solver.add(self.init)
        else:
            # Keep exactly the preceding SAT state's bits, including hidden registers.
            subst = z3.substitute(self.transition, (self.pre, self.state))
            solver.add(z3.simplify(subst))
        for name, v in (inputs | {"clock": clock}).items():
            expr = self.pins[name]
            solver.add(expr == (bool(v) if z3.is_bool(expr) else v))
        status = solver.check()
        assert status == z3.sat, (self.steps, status, solver.reason_unknown())
        model = solver.model()
        self.state = model.eval(self.next, model_completion=True)
        self.steps += 1
        if observe:
            outputs = {}
            for name in OUTPUTS:
                value = model.eval(self.pins[name], model_completion=True)
                outputs[name] = int(z3.is_true(value)) if z3.is_bool(value) else value.as_long()
            return outputs


def run_scenario(backend, idle):
    accepted = {}
    writes = {}
    retired = set()
    events = []
    pending_ack = None
    flushing = False
    previous = idle
    backend.advance(0, idle)
    for edge in range(1, 50):
        inputs = dict(idle, reset=int(edge <= 3), io_dcache_req_ready=1, io_csrCtrl_sbuffer_threshold=15)
        sq_empty = len(accepted) == len(STORES)
        flush = sq_empty and edge >= 10
        inputs.update(io_sqempty=int(sq_empty), io_flush_valid=int(flush))
        if edge >= 4 and not sq_empty:
            addr, data = STORES[len(accepted)]
            inputs.update(io_in_0_valid=1, io_in_0_bits_addr=addr, io_in_0_bits_vaddr=addr,
                          io_in_0_bits_data=data, io_in_0_bits_mask=0xff)
        if pending_ack is not None:
            inputs.update(io_dcache_main_pipe_hit_resp_valid=1, io_dcache_main_pipe_hit_resp_bits_id=pending_ack)

        if edge > 1:
            backend.advance(0, previous)
        pre = backend.advance(0, inputs, observe=True)
        post = backend.advance(1, inputs, observe=True)
        previous = inputs
        if inputs["io_in_0_valid"] and pre["io_in_0_ready"]:
            addr, data = inputs["io_in_0_bits_addr"], inputs["io_in_0_bits_data"]
            assert not flushing and addr not in accepted
            accepted[addr] = data
            events.append(dict(edge=edge, event="store_accepted", addr=hex(addr), data=hex(data)))
        if flush and not flushing:
            assert accepted == dict(STORES) and pre["io_flush_empty"] == 0
            flushing = True
            events.append(dict(edge=edge, event="flush_requested"))
        if pending_ack is not None:
            assert pending_ack in writes and pending_ack not in retired
            retired.add(pending_ack)
            events.append(dict(edge=edge, event="dcache_hit_response", id=pending_ack))
            pending_ack = None
        if not inputs["reset"] and pre["io_dcache_req_valid"] and inputs["io_dcache_req_ready"]:
            addr, ident = pre["io_dcache_req_bits_addr"], pre["io_dcache_req_bits_id"]
            mask, data = pre["io_dcache_req_bits_mask"], pre["io_dcache_req_bits_data"] & WORD_MASK
            assert flushing and ident not in writes and addr not in writes.values()
            assert addr in accepted and mask == 0xff and data == accepted[addr]
            writes[ident] = addr
            pending_ack = ident
            events.append(dict(edge=edge, event="dcache_write_accepted", id=ident,
                               addr=hex(addr), mask=hex(mask), data=hex(data)))
        if edge >= 4 and post["io_flush_empty"]:
            assert flushing and sq_empty and retired == set(writes) and set(writes.values()) == set(accepted)
            events.append(dict(edge=edge, event="flush_empty_after_edge"))
            return events
    pytest.fail("flush did not complete within 49 rising edges")


def test_three_stores_then_flush(tmp_path):
    design = json.loads((PACKAGE / "formal-model.json").read_text())
    idle = {n: 0 for n, p in design["ports"].items() if p["direction"] == "input"}
    dut = DUTSbuffer()
    try:
        simulator = run_scenario(VerilatorEdges(dut, idle), idle)
    finally:
        dut.Finish()
    (tmp_path / "simulation.json").write_text(json.dumps(simulator, indent=2))

    # Use the identical flattened RTL and clock lowering as Picker, with a packed
    # state so the complete SAT state can be carried from one transition to the next.
    shutil.copyfile(PACKAGE / "formal-debug/design.json", tmp_path / "design.json")
    yosys = shutil.which("yosys") or shutil.which("yowasp-yosys")
    assert yosys, "Yosys is required to build the packed model"
    subprocess.run([yosys, "-Qq", "-p", "read_json design.json; clk2fflogic; write_smt2 -stbv -wires model.smt2"],
                   cwd=tmp_path, check=True)
    formal = FormalEdges((tmp_path / "model.smt2").read_text(), idle)
    witness = run_scenario(formal, idle)
    (tmp_path / "formal-witness.json").write_text(json.dumps(witness, indent=2))
    assert witness == simulator
