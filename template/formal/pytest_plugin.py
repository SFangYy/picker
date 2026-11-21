"""Load with pytest -p <DUT package>.pytest_plugin."""
from importlib import import_module
import inspect
import json
from pathlib import Path

import pytest
import z3

from .failure_report import assertion_report

from .formal import Formal
from .python_checks import edge_checks
from .register_history import explain_reads, model_samples
from .scenario import Scenario
from .simulation_history import pytest_runtest_call, pytest_runtest_makereport, write_history

_FORMAL_DUT = object()


def pytest_addoption(parser):
    parser.addoption("--picker-formal-backend", choices=["z3", "sby", "formalmc"], default="z3",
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
    design = json.loads((Path(__file__).parent / "formal-model.json").read_text())
    reset = _reset(pyfuncitem.config, design)
    initial = (lambda pins: pins[reset[0]] == reset[1]) if reset else None
    try:
        depth = int(pyfuncitem.config.getini("picker_formal_depth"))
    except ValueError:
        raise pytest.UsageError("picker_formal_depth must be a positive integer") from None
    if depth < 1:
        raise pytest.UsageError("picker_formal_depth must be a positive integer")
    failures = []
    checks = edge_checks(pyfuncitem.obj, design["ports"], dut_test=True)
    use_formalmc = pyfuncitem.config.getoption("picker_formal_backend") == "formalmc"
    emit_sva = pyfuncitem.config.getoption("picker_emit_sva")
    if use_formalmc and pyfuncitem.config.getoption("picker_history"):
        raise pytest.UsageError("FormalMC witnesses currently use the native VCD; --picker-history requires Z3")
    if use_formalmc or emit_sva:
        from .formalmc import run_job, write_checker

        folder = pyfuncitem._request.getfixturevalue("tmp_path")
        for i, (kind, predicate) in enumerate(checks, 1):
            job = folder / (f"formalmc-{i}" if use_formalmc else f"sva-{i}")
            write_checker(Path(__file__).parent, job, design, reset, depth, kind, predicate)
            if not use_formalmc:
                pyfuncitem.user_properties.append(("picker", f"{kind} {predicate.__name__}: SVA files at {job}"))
                continue
            status = run_job(job, pyfuncitem.config.getoption("picker_formalmc_exec"), kind)
            line = f"{kind} {predicate.__name__}: {status} (FormalMC: {job})"
            pyfuncitem.user_properties.append(("picker", line))
            if status not in {"proved", "covered"}:
                failures.append(line)
        if failures:
            pytest.fail("\n".join(failures), pytrace=False)
        if use_formalmc:
            return True
    if pyfuncitem.config.getoption("picker_formal_backend") == "sby":
        from .sby import write_job
        from .sby_runner import run_sby

        if pyfuncitem.config.getoption("picker_history"):
            raise pytest.UsageError("SBY writes native witnesses; --picker-history requires the z3 backend")
        folder = pyfuncitem._request.getfixturevalue("tmp_path")
        for i, (kind, predicate) in enumerate(checks, 1):
            mode = "cover" if kind == "cover" else pyfuncitem.config.getoption("picker_sby_mode")
            engines = pyfuncitem.config.getini(f"picker_sby_{mode}_engines")
            job = folder / f"sby-{i}"
            write_job(Path(__file__).parent, job, design, reset, depth, kind, predicate, mode, engines)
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
    formal = Formal()
    for kind, predicate in checks:
        history = []

        def collect_history(failure, model):
            row = failure.trace[-1]
            reads = [(pin, failure.depth, row["after"][pin]) for pin in predicate.ports if pin in row["after"]]
            history.append(dict(event="checkpoint", backend="z3", location=predicate.location,
                                expression=predicate.expression, step=failure.depth))
            if reads:
                try:
                    top = formal.design["top"]
                    samples = model_samples(formal.model, top, model)
                    history.extend(explain_reads(Path(__file__).parent, top, failure.clock, samples, failure.depth, reads))
                except (ValueError, z3.Z3Exception) as exc:
                    history.append(dict(event="unresolved", reason=str(exc)))

        if kind == "assert":
            callback = collect_history if pyfuncitem.config.getoption("picker_history") else None
            result = formal.check(predicate, depth=depth, initial=initial, prove=True, on_counterexample=callback)
        else:
            result = formal.cover(predicate, depth=depth, initial=initial)
        pyfuncitem.user_properties.append(("picker", f"{kind} {result.name}: {result.status}"))
        if kind == "assert" and result.status == "fail":
            # Write the complete replay input before producing the short report.
            folder = pyfuncitem._request.getfixturevalue("tmp_path")
            stem = f"picker-failure-{len(failures) + 1}"
            witness = folder / (stem + ".json")
            witness.write_text(result.to_json())
            report = assertion_report(result, predicate, formal.design, Path(__file__).parent)
            log = folder / (stem + ".log")
            if history:
                path = folder / (stem + "-history.jsonl")
                write_history(path, history)
                report += f"\nRegister history: {path}"
            log.write_text(report + "\n")
            failures.append(f"{report}\nFailure log: {log}\nReplay JSON: {witness}")
        elif result.status not in {"proved", "covered"}:
            failures.append(result.to_json())
    if failures:
        pytest.fail("\n".join(failures), pytrace=False)
    return True


@pytest.fixture
def dut(request):
    design = json.loads((Path(__file__).parent / "formal-model.json").read_text())
    native = getattr(import_module(__package__), "DUT" + design["top"])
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
