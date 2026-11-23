"""Optional pytest integration for an exported DUT (--picker-dut)."""
from importlib import import_module
import inspect

import pytest

from ._history import pytest_runtest_call, pytest_runtest_makereport
from ._dut import load_dut

_FORMAL_DUT = object()


def pytest_addoption(parser):
    parser.addoption("--picker-dut", help="import name of the exported DUT package")
    parser.addini("picker_dut", "import name of the exported DUT package")
    parser.addoption("--picker-formal-backend", choices=["z3", "sby", "formalmc", "formalmc-vdb"], default="z3",
                     help="engine for marked Python formal properties")
    parser.addoption("--picker-sby-mode", choices=["prove", "bmc"], default="prove",
                     help="SBY mode for Python assert statements (cover goals use cover mode)")
    for mode in ("prove", "bmc", "cover"):
        parser.addini(f"picker_sby_{mode}_engines", f"SBY engine lines for {mode} tasks",
                      type="linelist", default=["smtbmc z3"])
    parser.addoption("--picker-emit-sva", action="store_true",
                     help="also save the RTL and a portable clocked SVA checker for each formal property")
    parser.addoption("--picker-formalmc-exec", default="FormalMC", help="FormalMC executable or launcher")
    parser.addoption("--picker-history", action="store_true", help="trace failed Python checks to register writes")
    parser.addini("picker_formal_depth", "edge bound and induction depth for formal tests", default="6")
    parser.addini("picker_reset", "reset input name and active level, for example 'rst 1'", type="args")


def pytest_configure(config):
    config.addinivalue_line("markers", "formal: prove Python assertions and reach cover goals on the DUT model")
    config.addinivalue_line("markers", "picker(modes): run this clocked scenario in sim and/or formal")


def pytest_generate_tests(metafunc):
    marker = metafunc.definition.get_closest_marker("picker")
    if metafunc.definition.get_closest_marker("formal") and "dut" in inspect.signature(metafunc.function).parameters:
        if marker is not None:
            raise pytest.UsageError("select either the formal property runner or picker scenario modes")
        # Direct parametrization shadows any native dut fixture, including one
        # imported from an existing UCAgent API module. Never construct it here.
        metafunc.parametrize("dut", [_FORMAL_DUT], ids=["formal"])
        return
    if marker is None:
        return
    modes = marker.kwargs.get("modes", ["sim", "formal"])
    if "dut" not in metafunc.fixturenames or not isinstance(modes, (tuple, list)) or not modes:
        raise pytest.UsageError("picker marker needs a dut fixture and a nonempty modes list")
    if any(mode not in ("sim", "formal") for mode in modes) or len(set(modes)) != len(modes):
        raise pytest.UsageError("picker modes must be unique entries from sim and formal")
    if "formal" in modes and metafunc.config.getoption("picker_formal_backend") != "z3":
        raise pytest.UsageError("external engines require a @pytest.mark.formal property with assert or cover")
    metafunc.parametrize("dut", modes, indirect=True)


def _reset(config, design):
    configured = config.getini("picker_reset")
    if configured:
        if len(configured) != 2 or configured[1] not in ("0", "1"):
            raise pytest.UsageError("picker_reset expects a pin name and 0 or 1")
        name, active = configured[0], int(configured[1])
        port = design["ports"].get(name)
        if not port or port["direction"] != "input" or port["width"] != 1:
            raise pytest.UsageError("picker_reset must name a one-bit input")
        if design["reset_idle"].get(name) == active:
            raise pytest.UsageError("picker_reset contradicts the RTL reset polarity")
        return name, active
    if len(design["reset_idle"]) == 1:
        name, idle = next(iter(design["reset_idle"].items()))
        return name, 1 - idle
    return None


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem):
    if pyfuncitem.funcargs.get("dut") is not _FORMAL_DUT:
        return None
    package, root, design = load_dut(pyfuncitem.config)
    reset = _reset(pyfuncitem.config, design)
    initial = (lambda pins: pins[reset[0]] == reset[1]) if reset else None
    try:
        depth = int(pyfuncitem.config.getini("picker_formal_depth"))
    except ValueError:
        raise pytest.UsageError("picker_formal_depth must be a positive integer") from None
    if depth < 1:
        raise pytest.UsageError("picker_formal_depth must be a positive integer")
    failures = []
    edge_checks = import_module(".python_checks", package.__name__).edge_checks
    checks = edge_checks(pyfuncitem.obj, design["ports"], dut_test=True)
    use_formalmc = pyfuncitem.config.getoption("picker_formal_backend") == "formalmc"
    emit_sva = pyfuncitem.config.getoption("picker_emit_sva")
    if pyfuncitem.config.getoption("picker_formal_backend") == "formalmc-vdb":
        check_native = import_module(".mc_native", package.__name__).check_native
        if emit_sva or pyfuncitem.config.getoption("picker_history"):
            raise pytest.UsageError("formalmc-vdb produces a native assertion and native VCD")
        folder = pyfuncitem._request.getfixturevalue("tmp_path")
        for result in check_native(design, checks, reset, folder,
                                   pyfuncitem.config.getoption("picker_formalmc_exec")):
            text = result.describe()
            pyfuncitem.user_properties.append(("picker", f"assert {text}"))
            if result.status != "proved":
                failures.append(text)
        if failures:
            pytest.fail("\n".join(failures), pytrace=False)
        return True
    if use_formalmc and pyfuncitem.config.getoption("picker_history"):
        raise pytest.UsageError("FormalMC witnesses currently use the native VCD; --picker-history requires Z3")
    if use_formalmc or emit_sva:
        mc = import_module(".formalmc", package.__name__)

        folder = pyfuncitem._request.getfixturevalue("tmp_path")
        for i, (kind, predicate) in enumerate(checks, 1):
            job = folder / (f"formalmc-{i}" if use_formalmc else f"sva-{i}")
            mc.write_checker(root, job, design, reset, depth, kind, predicate)
            if not use_formalmc:
                pyfuncitem.user_properties.append(("picker", f"{kind} {predicate.__name__}: SVA files at {job}"))
                continue
            status = mc.run_job(job, pyfuncitem.config.getoption("picker_formalmc_exec"), kind)
            line = f"{kind} {predicate.__name__}: {status} (FormalMC: {job})"
            pyfuncitem.user_properties.append(("picker", line))
            if status not in {"proved", "covered"}:
                failures.append(line)
        if failures:
            pytest.fail("\n".join(failures), pytrace=False)
        if use_formalmc:
            return True
    if pyfuncitem.config.getoption("picker_formal_backend") == "sby":
        write_job = import_module(".sby", package.__name__).write_job
        run_sby = import_module(".sby_runner", package.__name__).run_sby

        if pyfuncitem.config.getoption("picker_history"):
            raise pytest.UsageError("SBY writes native witnesses; --picker-history requires the z3 backend")
        folder = pyfuncitem._request.getfixturevalue("tmp_path")
        for i, (kind, predicate) in enumerate(checks, 1):
            mode = "cover" if kind == "cover" else pyfuncitem.config.getoption("picker_sby_mode")
            engines = pyfuncitem.config.getini(f"picker_sby_{mode}_engines")
            job = folder / f"sby-{i}"
            write_job(root, job, design, reset, depth, kind, predicate, mode, engines)
            status = run_sby(job / "job.sby", job / "work")
            if status == "PASS":
                status = {"cover": "covered", "bmc": "bounded_pass", "prove": "proved"}[mode]
            elif status == "FAIL":
                status = "unreached" if mode == "cover" else "fail"
            else:
                status = status.lower()
            line = f"{kind} {predicate.__name__}: {status} (SBY {mode}: {job})"
            pyfuncitem.user_properties.append(("picker", line))
            if status not in {"covered", "bounded_pass", "proved"}:
                failures.append(line)
        if failures:
            pytest.fail("\n".join(failures), pytrace=False)
        return True
    formal = import_module(".formal", package.__name__).Formal()
    trace_log = import_module(".trace_log", package.__name__)
    for kind, predicate in checks:
        def record(failure, model):
            folder = pyfuncitem._request.getfixturevalue("tmp_path")
            stem = f"picker-failure-{len(failures) + 1}"
            failures.append(trace_log.record_failure(formal, predicate, failure, model, folder, stem,
                                                     pyfuncitem.config.getoption("picker_history")))

        if kind == "assert":
            result = formal.check(predicate, depth=depth, initial=initial, prove=True, on_counterexample=record)
        else:
            result = formal.cover(predicate, depth=depth, initial=initial)
        pyfuncitem.user_properties.append(("picker", f"{kind} {result.name}: {result.status}"))
        if result.status not in {"proved", "covered", "fail"}:
            failures.append(result.to_json())
    if failures:
        pytest.fail("\n".join(failures), pytrace=False)
    return True


@pytest.fixture
def dut(request):
    package, _, design = load_dut(request.config)
    Scenario = import_module(".scenario", package.__name__).Scenario
    native = getattr(package, "DUT" + design["top"])
    reset = _reset(request.config, design)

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
