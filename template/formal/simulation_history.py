"""Link failed Python tuple comparisons to the native reads that supplied them."""
import ast
from collections import deque
import dis
from functools import lru_cache
from importlib import import_module
import json
from pathlib import Path
import sys

import pytest

from .register_history import WaveSamples, explain_reads

_PACKAGE = Path(__file__).parent
_TRACE = pytest.StashKey()
_PENDING = pytest.StashKey()


@lru_cache(maxsize=128)
def _read_sites(code):
    path = Path(code.co_filename)
    positions = {i.offset: i.positions for i in dis.get_instructions(code, show_caches=True)}
    slots = {}
    for stmt in ast.walk(ast.parse(path.read_text())):
        if not isinstance(stmt, ast.Return) or not isinstance(stmt.value, ast.Tuple):
            continue
        for slot, expr in enumerate(stmt.value.elts):
            if (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "int"
                    and len(expr.args) == 1 and not expr.keywords):
                expr = expr.args[0]
            if isinstance(expr, ast.Attribute) and expr.attr == "value":
                slots[(expr.lineno, expr.end_lineno, expr.col_offset, expr.end_col_offset)] = slot
    return {offset: slots[tuple(pos)] for offset, pos in positions.items() if tuple(pos) in slots}


class ReadTrace:
    def __init__(self, dut, root, ports):
        self.dut = dut
        self.root = root
        self.pins = {id(getattr(dut, name)): name for name in ports}
        self.pending = {}
        self.samples = deque(maxlen=512)

    def read(self, frame, pin, value):
        port = self.pins.get(id(pin))
        path = Path(frame.f_code.co_filename)
        if port is None or type(value) is not int or not path.is_relative_to(self.root) or not path.is_file():
            return
        try:
            slot = _read_sites(frame.f_code).get(frame.f_lasti)
        except (OSError, SyntaxError, UnicodeError):
            return
        if slot is not None:
            self.pending.setdefault(frame, {})[slot] = dict(
                port=port, value=value, step=int(self.dut.xclock.clk), file=str(path), line=frame.f_lineno)

    def returned(self, frame, event, value):
        if event == "return":
            reads = self.pending.pop(frame, None)
            if reads and type(value) is tuple and set(reads) == set(range(len(value))):
                if all(type(v) is int and reads[i]["value"] == v for i, v in enumerate(value)):
                    self.samples.append((value, reads))

    def checkpoint(self, entry, edge):
        path = Path(entry.path)
        line = entry.lineno + 1
        node = next((n.test for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.Assert)
                     and n.lineno <= line <= n.end_lineno), None)
        yield dict(event="checkpoint", file=str(path), line=line, step=edge,
                   expression=ast.unparse(node) if node else None)
        if (isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq)
                and isinstance(node.left, ast.Name) and isinstance(node.comparators[0], ast.Name)):
            left = entry.frame.f_locals.get(node.left.id)
            right = entry.frame.f_locals.get(node.comparators[0].id)
            linked = False
            for value, reads in self.samples:
                if value is not left and value is not right:
                    continue
                other = right if value is left else left
                if type(other) is tuple and len(other) == len(value) and all(type(v) is int for v in other):
                    for slot, observed in reads.items():
                        yield dict(event="pin_read", **observed, slot=slot, compared_to=other[slot],
                                   mismatch=value[slot] != other[slot])
                    linked = True
            if linked:
                return
        yield dict(event="unresolved", reason="no retained direct tuple read linked to this comparison")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    if not item.config.getoption("picker_history"):
        yield
        return
    package = import_module(__package__)
    design = json.loads((_PACKAGE / "formal-model.json").read_text())
    native_type = getattr(package, "DUT" + design["top"])
    duts = [obj for obj in item.funcargs.values() if isinstance(obj, native_type)]
    if len(duts) != 1:
        yield
        return
    trace = ReadTrace(duts[0], Path(item.config.rootpath), design["ports"])
    item.stash[_TRACE] = (trace, design)
    if sys.getprofile() is not None:
        yield
        return
    pin_type = package.xsp.XData
    getter = pin_type.__getattribute__

    def get(pin, name):
        value = getter(pin, name)
        if name == "value":
            trace.read(sys._getframe(1), pin, value)
        return value

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pin_type, "__getattribute__", get)
        sys.setprofile(trace.returned)
        try:
            yield
        finally:
            sys.setprofile(None)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    report = (yield).get_result()
    if report.when == "call" and call.excinfo and call.excinfo.errisinstance(AssertionError) and _TRACE in item.stash:
        trace, design = item.stash[_TRACE]
        edge = int(trace.dut.xclock.clk)
        events = [dict(event="test", nodeid=item.nodeid, backend="verilator")]
        events.extend(trace.checkpoint(call.excinfo.traceback[-1], edge))
        path = item._request.getfixturevalue("tmp_path") / "picker-history.jsonl"
        wave = trace.dut._picker_waveform if trace.dut._picker_continuous_wave else None
        item.stash[_PENDING] = (path, events, wave, tuple(trace.dut._picker_clocks), edge, design)
        report.sections.append(("Picker register history", str(path)))
    if report.when == "teardown" and _PENDING in item.stash:
        path, events, wave, clocks, edge, design = item.stash[_PENDING]
        reads = [(r["port"], r["step"], r["value"]) for r in events if r["event"] == "pin_read" and r["mismatch"]]
        if reads:
            try:
                if not wave or clocks != (design["clock"],):
                    raise ValueError("need a continuous waveform and one bound design clock")
                samples = WaveSamples(wave, design["top"], clocks[0], edge)
                events.extend(explain_reads(_PACKAGE, design["top"], clocks[0], samples.value, edge, reads))
            except (ImportError, OSError, ValueError, RuntimeError) as exc:
                events.append(dict(event="unresolved", reason=str(exc)))
        write_history(path, events)


def write_history(path, events):
    path.write_text("".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events))
