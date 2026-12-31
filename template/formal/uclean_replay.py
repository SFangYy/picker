"""Replay reset-reachable two-entry FIFO counterexamples on Picker DUTs."""

from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
import re
import sys

from .fifo_reference import build_fifo_reference_ir
from .property_ir import evaluate_property_ir

_INPUTS = {"reset": 1, "enq_valid": 1, "enq_data": 8, "deq_ready": 1}
_OUTPUTS = {"enq_ready": 1, "deq_valid": 1, "deq_data": 8}


class ReplayRejectedError(ValueError):
    """The formal report does not establish a replayable trace."""


def _object(value):
    return value if isinstance(value, dict) else {}


def _is_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _z3_trace(report):
    if (
        report.get("verifier", "z3") != "z3"
        or not _is_digest(report.get("model_fingerprint"))
        or not _is_digest(report.get("property_digest"))
    ):
        raise ReplayRejectedError("Missing or unrecognized Z3 provenance")
    if report.get("replay_eligible") is True:
        return _object(report.get("counterexample")).get("trace")
    if report.get("mode") in ("step", "bmc") and report.get("kind") == "assert":
        return report.get("trace")
    raise ReplayRejectedError(
        "Expected Z3 induction or per-assertion verify provenance"
    )


def _audit_record(report):
    return (
        report
        if report.get("command") == "audit-lean"
        else _object(report.get("audit_record"))
    )


def _json_digest(value):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return sha256(data.encode("utf-8")).hexdigest()


def _valid_audit_seal(record, bindings, submission):
    # U04 v1 hashes ordered JSON; restore the producer's field order even
    # when a caller has loaded a JSON file with sorted keys.
    keys = (
        "model_sha256",
        "goal_source_sha256",
        "statement_sha256",
        "assumptions_sha256",
        "sampling_sha256",
        "initial_scope_sha256",
        "toolchain_sha256",
        "toolchain",
        "proof_sha256",
        "witness_sha256",
        "audit_sha256",
        "submission",
        "verdict",
    )
    axioms = record.get("axioms")
    steps = submission.get("witness")
    if (
        bindings.keys() != set(keys)
        or not isinstance(axioms, list)
        or any(a not in ("propext", "Classical.choice", "Quot.sound") for a in axioms)
        or not isinstance(steps, list)
        or not submission.keys()
        == {
            "sampling",
            "initial_scope",
            "assumptions",
            "statement",
            "witness",
            "candidate_finder",
        }
    ):
        return False
    witness = []
    for step in steps:
        if (
            _object(step).keys() != {"state", "inputs", "next_state", "outputs"}
            or not isinstance(step["inputs"], dict)
            or not isinstance(step["outputs"], dict)
        ):
            return False
        witness.append(
            dict(
                state=step["state"],
                inputs=dict(sorted(step["inputs"].items())),
                next_state=step["next_state"],
                outputs=dict(sorted(step["outputs"].items())),
            )
        )
    ordered = {key: bindings[key] for key in keys}
    ordered["submission"] = {
        key: submission[key]
        for key in (
            "sampling",
            "initial_scope",
            "assumptions",
            "statement",
            "witness",
            "candidate_finder",
        )
    }
    ordered["submission"]["witness"] = witness
    return bindings["witness_sha256"] == _json_digest(witness) and record[
        "sha256"
    ] == _json_digest([ordered, axioms, False])


def _lean_trace(report):
    record = _audit_record(report)
    bindings = _object(record.get("bindings"))
    submission = _object(bindings.get("submission"))
    if (
        record.get("command") != "audit-lean"
        or record.get("version") != 1
        or record.get("exit_code") != 0
        or record.get("verdict") != "COUNTEREXAMPLE"
        or bindings.get("verdict") != "COUNTEREXAMPLE"
        or record.get("cache") is not False
        or record.get("search") is not False
        or record.get("lrat_replayed") is not False
        or record.get("sampling") not in ("before_edge", "after_edge")
        or record.get("initial_scope") not in ("init", "all")
        or not _is_digest(record.get("sha256"))
        or not _is_digest(bindings.get("model_sha256"))
        or not _is_digest(bindings.get("witness_sha256"))
        or any(
            source.get("verifier") != "lean_kernel"
            or source.get("verification_mode") != "kernel_step_witness"
            for source in (report, record)
        )
        or any(
            not (report.get(key) == record.get(key) == submission.get(key))
            for key in ("witness", "sampling", "initial_scope")
        )
        or not _valid_audit_seal(record, bindings, submission)
    ):
        raise ReplayRejectedError(
            "Missing or inconsistent Lean kernel audit provenance"
        )
    return record.get("witness")


def validate_counterexample(report):
    """Validate a formal result before opening a simulator."""
    report = _object(report)
    verdict = report.get("verdict")
    if verdict == "CTI" or report.get("replay_eligible") is False:
        raise ReplayRejectedError(
            f"{verdict}: no replay-eligible counterexample; an inductive CTI may be unreachable"
        )
    if verdict != "COUNTEREXAMPLE":
        raise ReplayRejectedError(
            f"Expected a verified COUNTEREXAMPLE, got {verdict!r}"
        )
    engine = report.get("engine")
    if engine == "z3" and "command" not in report:
        trace = _z3_trace(report)
    elif engine == "lean" or (
        "engine" not in report and report.get("command") == "audit-lean"
    ):
        trace = _lean_trace(report)
    else:
        raise ReplayRejectedError("Missing or unrecognized counterexample provenance")
    if not isinstance(trace, list) or len(trace) < 2:
        raise ReplayRejectedError(
            "Expected synchronous reset edge 1 and a later failing edge"
        )
    reset = _object(_object(trace[0]).get("inputs")).get("reset")
    if type(reset) is not int or reset != 1:
        raise ReplayRejectedError(
            "Unrecoverable initial state: edge 1 must assert synchronous reset"
        )
    previous = None
    for edge, step in enumerate(trace, start=1):
        step = _object(step)
        number = step.get("edge", edge)
        if (
            type(number) is not int
            or number != edge
            or any(
                type(step.get(key)) is not int or step[key] < 0
                for key in ("state", "next_state")
            )
            or (edge > 1 and previous != step["state"])
        ):
            raise ReplayRejectedError(
                f"Malformed or disconnected witness at edge {edge}"
            )
        previous = step["next_state"]
    claimed_edge = _object(report.get("counterexample")).get("edge", len(trace))
    if type(claimed_edge) is not int or claimed_edge != len(trace):
        raise ReplayRejectedError("Counterexample failure edge does not end the trace")
    return trace


def evaluate_fifo_trace(samples):
    """Annotate public-port samples with the independent FIFO queue and IR verdicts."""
    spec = build_fifo_reference_ir(include_invariants=False)
    # Empty slots are unobservable to the property; use zero as their concrete
    # initial value, independent of the formal witness and the simulator.
    ghost = {decl["name"]: decl.get("reset_value", 0) for decl in spec["ghost_state"]}
    cycles = []
    for edge, sample in enumerate(samples, start=1):
        inputs = sample["inputs"]
        before = sample["before_edge"]
        judgment = evaluate_property_ir(
            spec, {"before_edge": {**before, **inputs}}, ghost
        )
        active = all(judgment["assumes"])
        cycles.append(
            dict(
                sample,
                edge=edge,
                ghost_before=ghost,
                ghost_after=judgment["ghost_update"],
                property_passed=judgment["passed"] if active else None,
                expected_deq_data=ghost["ref_slot0"]
                if active and ghost["ref_count"]
                else None,
                actual_deq_data=before["deq_data"]
                if active and before["deq_valid"]
                else None,
                full_replacement=bool(
                    active
                    and ghost["ref_count"] == 2
                    and inputs["enq_valid"]
                    and inputs["deq_ready"]
                    and before["enq_ready"]
                    and before["deq_valid"]
                ),
            )
        )
        ghost = judgment["ghost_update"]
    return cycles


def _port_values(values, widths, edge, label):
    if not isinstance(values, dict) or values.keys() != widths.keys():
        raise ReplayRejectedError(
            f"Edge {edge}: expected all and only FIFO {label} ports"
        )
    for name, value in values.items():
        if type(value) is not int or not 0 <= value < 1 << widths[name]:
            raise ReplayRejectedError(
                f"Edge {edge}: {label} {name} must fit {widths[name]} bits"
            )
    return dict(values)


def _lean_model_digest(model_path):
    # U04 binds the generated property-free source closure in this order.
    manifest = json.loads((model_path / "manifest.json").read_text(encoding="utf-8"))
    modules = ["Runtime", "VerificationBase", manifest["model_module"]]
    modules.extend(manifest.get("gate_modules", []))
    modules.extend(
        m["lean"] for _, m in sorted(manifest.get("rtl_modules", {}).items())
    )
    if manifest.get("hierarchical"):
        modules.append("VerificationBridge")
    if manifest["properties"]:
        raise ReplayRejectedError(
            "Expected a property-free uClean export for Lean replay"
        )
    modules.append("Verification")
    files = ["lean-toolchain", "lakefile.toml", "manifest.json", "model.ir.json"]
    files.extend(f"{module}.lean" for module in modules)
    digest = sha256()
    for name in files:
        digest.update(
            sha256((model_path / name).read_bytes()).hexdigest().encode("ascii")
        )
    return digest.hexdigest()


def _check_dut_binding(report, metadata):
    if (
        "model_fingerprint" in report
        and report["model_fingerprint"] != metadata.build_fingerprint
    ):
        raise ReplayRejectedError(
            "Counterexample provenance does not match the DUT export"
        )
    if report.get("engine") != "z3":
        bindings = _audit_record(report)["bindings"]
        if bindings["model_sha256"] != _lean_model_digest(metadata.model_path):
            raise ReplayRejectedError(
                "Lean audit provenance does not match the DUT export"
            )


def _load_package(package):
    if isinstance(package, str) and package.isidentifier():
        return import_module(package)
    if isinstance(package, (str, Path)):
        path = Path(package).resolve()
        parent = str(path.parent)
        sys.path.insert(0, parent)
        try:
            package = import_module(path.name)
        finally:
            sys.path.remove(parent)
        if Path(package.__file__).resolve().parent != path:
            raise ReplayRejectedError(
                f"Loaded a different Picker package named {path.name}"
            )
    return package


def _simulate(package, stimulus):
    name = package.__name__.rpartition(".")[2]
    if not name.startswith("UT_"):
        raise ReplayRejectedError("Expected an exported Picker UT_<top> package")
    factory = getattr(package, "DUT" + name[3:])
    if factory.SIMULATOR != "verilator":
        raise ReplayRejectedError("Replay requires a Verilator Picker package")
    dut = factory()
    samples = []
    try:
        clock = dut.xport["clk"]
        clock.AsImmWrite()
        ports = {name: dut.xport[name] for name in _INPUTS}
        for port in ports.values():
            port.AsImmWrite()
        outputs = {name: dut.xport[name] for name in _OUTPUTS}
        for inputs in stimulus:
            clock.value = 0
            for name, port in ports.items():
                port.value = inputs[name]
            dut.RefreshComb()
            before = {name: int(port.value) for name, port in outputs.items()}
            clock.value = 1
            dut.RefreshComb()
            after = {name: int(port.value) for name, port in outputs.items()}
            samples.append(dict(inputs=inputs, before_edge=before, after_edge=after))
    finally:
        dut.Finish()
    return evaluate_fifo_trace(samples)


def _first_mismatch(cycles):
    replacement = None
    for row in cycles:
        if row["property_passed"] is False:
            return dict(row, full_replacement_event=replacement)
        if row["full_replacement"]:
            replacement = row
    return None


def _write_json(path, value):
    path.write_text(
        json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )


def replay(report, dut_package, *, good_dut_package=None, output_dir=None):
    """Replay one formal counterexample using fresh Picker Verilator instances.

    Packages can be imported modules, import names, or paths to ``UT_<top>``.
    A simulated assertion failure and witness agreement are reported separately.
    When ``output_dir`` is given, writes the original counterexample, per-cycle
    simulation log, first mismatch, and optional good-design comparison as JSON.
    """
    trace = validate_counterexample(report)
    stimulus = [
        _port_values(step.get("inputs"), _INPUTS, edge, "input")
        for edge, step in enumerate(trace, start=1)
    ]
    dut = _load_package(dut_package)
    _check_dut_binding(report, dut.uclean_package)
    sampling = "after_edge" if report.get("engine") == "z3" else report["sampling"]
    for edge, step in enumerate(trace, start=1):
        _port_values(step.get("outputs"), _OUTPUTS, edge, "witness output")
    cycles = _simulate(dut, stimulus)
    mismatches = []
    for row, step in zip(cycles, trace):
        observations = step.get("observations", {})
        differences = []
        for phase, claims in (
            ("before_edge", observations.get("before_edge", {})),
            (sampling, step["outputs"]),
            ("after_edge", observations.get("after_edge", {})),
        ):
            if row["edge"] == 1 and phase == "before_edge":
                # A synchronous reset cannot reproduce the witness's power-up
                # state. Keep this sample, and compare from the reset output on.
                continue
            for name in _OUTPUTS:
                if name in claims and row[phase][name] != claims[name]:
                    differences.append(
                        dict(
                            edge=row["edge"],
                            phase=phase,
                            port=name,
                            witness=claims[name],
                            simulated=row[phase][name],
                        )
                    )
        row["witness_match"] = not differences
        row["witness_unchecked_phases"] = ["before_edge"] if row["edge"] == 1 else []
        mismatches.extend(differences)
    result = dict(
        cycles=cycles,
        first_mismatch=_first_mismatch(cycles),
        witness_match=not mismatches,
        witness_mismatches=mismatches,
    )
    if good_dut_package is not None:
        good_cycles = _simulate(_load_package(good_dut_package), stimulus)
        mismatch = _first_mismatch(good_cycles)
        result["good_design_comparison"] = dict(
            cycles=good_cycles,
            property_passed=mismatch is None,
            first_mismatch=mismatch,
        )
    if output_dir is not None:
        directory = Path(output_dir)
        directory.mkdir(parents=True, exist_ok=True)
        _write_json(directory / "original_counterexample.json", report)
        _write_json(directory / "per_cycle_simulation.json", result["cycles"])
        _write_json(directory / "first_mismatch.json", result["first_mismatch"])
        if "good_design_comparison" in result:
            _write_json(
                directory / "good_design_comparison.json",
                result["good_design_comparison"],
            )
    return result
