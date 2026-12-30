"""Connect pytest failure hooks to the DUT package's trace recorder."""
from importlib import import_module
from pathlib import Path

import pytest

from ._dut import load_dut

_TRACE = pytest.StashKey()
_PENDING = pytest.StashKey()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    if not item.config.getoption("picker_history"):
        yield
        return
    package, _, design = load_dut(item.config)
    native_type = getattr(package, "DUT" + design["top"])
    duts = [obj for obj in item.funcargs.values() if isinstance(obj, native_type)]
    if len(duts) != 1:
        yield
        return
    trace_log = import_module(".trace_log", package.__name__)
    trace = trace_log.ReadTrace(duts[0], Path(item.config.rootpath), design["ports"])
    item.stash[_TRACE] = (trace, design)
    with trace_log.capture_reads(trace, package.xsp.XData):
        yield


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    report = (yield).get_result()
    if report.when == "call" and call.excinfo and call.excinfo.errisinstance(AssertionError) and _TRACE in item.stash:
        trace, design = item.stash[_TRACE]
        edge = int(trace.dut.xclock.clk)
        events = [dict(event="test", nodeid=item.nodeid, backend="verilator")]
        entry = call.excinfo.traceback[-1]
        events.extend(trace.checkpoint(entry.path, entry.lineno + 1, entry.frame.f_locals, edge))
        path = item._request.getfixturevalue("tmp_path") / "picker-history.jsonl"
        wave = trace.dut._picker_waveform if trace.dut._picker_continuous_wave else None
        item.stash[_PENDING] = (path, events, wave, tuple(trace.dut._picker_clocks), edge, design)
        package, _, _ = load_dut(item.config)
        has_index = (Path(package.__file__).parent / "history_db.py").is_file()
        detail = f"{path}\nPicker evidence: {path.with_suffix('.sqlite')}" if has_index else str(path)
        report.sections.append(("Picker register history", detail))
    if report.when == "teardown" and _PENDING in item.stash:
        package, _, _ = load_dut(item.config)
        trace_log = import_module(".trace_log", package.__name__)
        trace_log.complete_simulation_history(*item.stash[_PENDING])
