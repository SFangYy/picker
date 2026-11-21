"""Load with pytest -p <DUT package>.pytest_plugin."""
from importlib import import_module
import json
from pathlib import Path

import pytest

from .scenario import Scenario


def pytest_addoption(parser):
    parser.addini("picker_reset", "reset input name and active level, for example 'rst 1'", type="args")


def pytest_configure(config):
    config.addinivalue_line("markers", "picker(modes): run this clocked scenario in sim and/or formal")


def pytest_generate_tests(metafunc):
    marker = metafunc.definition.get_closest_marker("picker")
    if marker is None:
        return
    modes = marker.kwargs.get("modes", ["sim", "formal"])
    if "dut" not in metafunc.fixturenames or not isinstance(modes, (tuple, list)) or not modes:
        raise pytest.UsageError("picker marker needs a dut fixture and a nonempty modes list")
    if any(mode not in ("sim", "formal") for mode in modes) or len(set(modes)) != len(modes):
        raise pytest.UsageError("picker modes must be unique entries from sim and formal")
    metafunc.parametrize("dut", modes, indirect=True)


@pytest.fixture
def dut(request):
    design = json.loads((Path(__file__).parent / "formal-model.json").read_text())
    native = getattr(import_module(__package__), "DUT" + design["top"])
    configured = request.config.getini("picker_reset")
    reset = None
    if configured:
        if len(configured) != 2 or configured[1] not in ("0", "1"):
            raise pytest.UsageError("picker_reset expects a pin name and 0 or 1")
        reset = configured[0], int(configured[1])
    elif len(design["reset_idle"]) == 1:
        name, idle = next(iter(design["reset_idle"].items()))
        reset = name, 1 - idle

    def report(kind, result):
        line = f"edge {result.depth}: {kind} {result.name}: {result.status}"
        request.node.user_properties.append(("picker", line))

    scenario = Scenario(request.param, native, reset, report)
    try:
        yield scenario
    finally:
        if scenario.native is not None:
            scenario.native.Finish()


def pytest_terminal_summary(terminalreporter):
    rows = []
    for reports in terminalreporter.stats.values():
        for report in reports:
            if getattr(report, "when", None) == "call":
                rows.extend(f"{report.nodeid}  {value}" for key, value in report.user_properties if key == "picker")
    if rows:
        terminalreporter.write_sep("-", "Picker checks")
        for row in rows:
            terminalreporter.write_line(row)
