"""Concrete/symbolic agreement on ports of different widths and guarded coverage."""
from pathlib import Path
import sys

import pytest

z3 = pytest.importorskip("z3")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "template/formal"))
from failure_report import assertion_report
from mc_replay import input_events
from python_checks import cover, edge_checks
sys.path.pop(0)


def property_with_branches(request, grant):
    if request >= 2:
        assert 0 <= (grant & ~request) < 1
    else:
        cover("reached", (grant or request) + 1 == 4)


def test_symbolic_and_python_agree():
    ports = {"request": {"direction": "input"}, "grant": {"direction": "output"}}
    (_, assertion), (_, goal) = edge_checks(property_with_branches, ports)
    for request in range(4):
        for grant in range(8):
            before = {"request": z3.BitVecVal(request, 2)}
            after = {"grant": z3.BitVecVal(grant, 3)}
            try:
                property_with_branches(request, grant)
                holds = True
            except AssertionError:
                holds = False
            assert z3.is_true(z3.simplify(assertion(before, after))) == holds
            assert z3.is_true(z3.simplify(goal(before, after))) == (request < 2 and (grant or request) + 1 == 4)


def test_rejects_non_port_reference():
    def bad(request):
        assert len([request]) == 1
    (_, assertion), = edge_checks(bad, {"request": {"direction": "input"}})
    with pytest.raises(ValueError, match="unsupported Python check expression"):
        assertion({"request": z3.BitVecVal(1, 2)}, {})


LANE_MASK = 4


def test_native_port_reads_and_local_assignments():
    def property_fn(dut):
        masked = dut.request.value & LANE_MASK
        if masked:
            assert dut.grant.value == masked
        else:
            cover("idle", dut.grant.value == 0)

    ports = {"request": {"direction": "input"}, "grant": {"direction": "output"}}
    (_, assertion), (_, goal) = edge_checks(property_fn, ports, dut_test=True)
    source = compile(assertion.replay_check(), "<generated replay>", "exec")
    for request in (0, 4, 5):
        for grant in (0, 1, 4):
            row = {"request": request, "grant": grant}
            if request & LANE_MASK and grant != 4:
                with pytest.raises(AssertionError):
                    exec(source, {"row": row})
            else:
                exec(source, {"row": row})
            # Give each opposite phase a different value to catch sampling mistakes.
            before = {"request": z3.BitVecVal(request, 3), "grant": z3.BitVecVal(7, 3)}
            after = {"request": z3.BitVecVal(7, 3), "grant": z3.BitVecVal(grant, 3)}
            assert z3.is_true(z3.simplify(assertion(before, after))) == (not request & LANE_MASK or grant == 4)
            assert z3.is_true(z3.simplify(goal(before, after))) == (not request & LANE_MASK and grant == 0)


def test_rejects_unused_drive_in_formal_pytest():
    def property_fn(dut):
        unused = dut.Step()
        assert dut.grant.value == 0

    with pytest.raises(ValueError, match="dut.Step"):
        edge_checks(property_fn, {"grant": {"direction": "output"}}, dut_test=True)


def test_failure_report_uses_only_the_failing_assertion_and_guard(tmp_path):
    from types import SimpleNamespace

    def checks(dut):
        unused = dut.noise.value
        masked = dut.grant.value & dut.request.value
        if dut.enable.value:
            assert masked == dut.grant.value

    ports = {name: {"direction": "input", "width": width}
             for name, width in [("noise", 1), ("enable", 1), ("request", 6)]}
    ports["grant"] = {"direction": "output", "width": 6}
    (_, predicate), = edge_checks(checks, ports, dut_test=True)
    row = {"edge": 2, "inputs": {"request": 32, "enable": 1, "noise": 0},
           "before": {"grant": 0}, "after": {"grant": 1}}
    report = assertion_report(SimpleNamespace(trace=[row], clock="clk"), predicate, {"ports": ports}, tmp_path)
    assert "assert masked == dut.grant.value" in report
    assert "pre  enable = 1" in report and "noise" not in report
    assert "left=0, right=1" in report and "differing bits (LSB=0): 0" in report
    assert "unresolved" in report


def _eventual_test_marker(condition):
    raise AssertionError("marker should only be interpreted")


def test_eventual_response_can_arrive_after_guard_drops():
    def property_fn(dut):
        if dut.lsu.cmd.accepted.value:
            _eventual_test_marker(dut.lsu.rsp.valid.value)

    ports = {key: {"direction": "output"} for key in ("lsu.cmd.accepted", "lsu.rsp.valid")}
    with pytest.raises(ValueError, match="expected assert or cover"):
        edge_checks(property_fn, ports, dut_test=True)
    checks = dict(edge_checks(property_fn, ports, dut_test=True, eventual_marker=_eventual_test_marker))

    for accepted, valid in [(1, 0), (0, 1), (1, 1), (0, 0)]:
        sample = {key: z3.BitVecVal(v, 1) for key, v in zip(ports, (accepted, valid))}
        assert z3.is_true(z3.simplify(checks["trigger"]({}, sample))) == bool(accepted)
        assert z3.is_true(z3.simplify(checks["response"]({}, sample))) == bool(valid)


def test_mc_replay_extracts_only_concrete_top_level_inputs(tmp_path):
    wave = tmp_path / "goal.vcd"
    header = """$scope module chip $end
$var wire 2 ! data[1:0] $end
$var wire 1 @ clk $end
$scope module child $end
$var wire 1 + clk $end
$upscope $end
$upscope $end
$enddefinitions $end
"""
    widths = {"data": 2, "clk": 1}
    wave.write_text(header + "#0\nb01 !\n0@\nx+\n#10\n1@\n#11\nb10 !\n#12\n")
    assert input_events(wave, "chip", widths) == [
        (0, {"clk": 0, "data": 1}), (10, {"clk": 1}), (11, {"data": 2}), (12, {})]
    wave.write_text(header + "#0\nb0x !\n0@\n")
    with pytest.raises(ValueError, match="concrete timed value"):
        input_events(wave, "chip", widths)


def test_fixed_width_and_indexed_loop_agree_with_native_python():
    from types import SimpleNamespace

    def prop(dut):
        total = -1
        for slot in range(2):
            total = (total + (dut.bus[slot].value << 1)) % (1 << 3)
            assert dut.resp[slot].value == total

    ports = {f'{base}_{i}': {'width': 3, 'direction': direction}
             for base, direction in [('bus', 'input'), ('resp', 'output')] for i in range(2)}
    checks = edge_checks(prop, ports, dut_test=True, sample='before_edge')
    for x in range(8):
        for y in range(8):
            for off_by_one in (0, 1):
                bus = [x, y]
                resp = [(-1 + 2*x) % 8, (-1 + 2*x + 2*y + off_by_one) % 8]
                dut = SimpleNamespace(**{k: [SimpleNamespace(value=v) for v in values]
                                         for k, values in [('bus', bus), ('resp', resp)]})
                row = {f'{k}_{i}': v for k, values in [('bus', bus), ('resp', resp)] for i, v in enumerate(values)}
                pre = {k: z3.BitVecVal(v, 3) for k, v in row.items()}
                for i, (_, check) in enumerate(checks):
                    holds = i == 0 or not off_by_one
                    assert check.loop_indices == {'slot': i}
                    assert f'[slot={i}]' in check.__name__
                    assert z3.is_true(z3.simplify(check(pre, {}))) == holds
                    if holds:
                        exec(check.replay_check(), {'row': row})
                    else:
                        with pytest.raises(AssertionError):
                            exec(check.replay_check(), {'row': row})
                if off_by_one:
                    with pytest.raises(AssertionError):
                        prop(dut)
                else:
                    prop(dut)


def test_rejects_dynamic_slot_and_range_and_missing_port():
    def dynamic_range(dut):
        for slot in range(dut.n.value):
            assert dut.bus[slot].value == 0

    def dynamic_slot(dut):
        assert dut.bus[dut.n.value].value == 0

    def missing_lane(dut):
        for slot in range(3):
            assert dut.bus[slot].value == 0

    ports = {p: {'direction': 'input'} for p in ('n', 'bus_0', 'bus_1')}
    for fn, message in [(dynamic_range, 'fixed integer'), (dynamic_slot, 'fixed integer'),
                        (missing_lane, 'unknown DUT port')]:
        with pytest.raises(ValueError, match=message):
            edge_checks(fn, ports, dut_test=True)


def test_guarded_loop_with_conditional_write_and_hold():
    def prop(dut):
        total = 0
        if dut.enable.value:
            for slot in range(1, -1, -1):
                if dut.bus[slot].value:
                    total = total + 1
                assert dut.resp[slot].value == total
        assert total == dut.count.value

    names = ('enable', 'bus_1', 'bus_0', 'resp_1', 'resp_0', 'count')
    ports = {p: {'direction': 'input'} for p in names}
    checks = edge_checks(prop, ports, dut_test=True)
    for enabled in (0, 1):
        for x in (0, 1):
            for y in (0, 1):
                for error in (0, 1):
                    values = (enabled, x, y, x, x+y, enabled*(x+y)+error)
                    pins = {p: z3.BitVecVal(v, 3) for p, v in zip(names, values)}
                    assert [z3.is_true(z3.simplify(ch(pins, {}))) for _, ch in checks] == [True, True, not error]
