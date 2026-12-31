"""B02 Dispatch/Rename benchmark inputs, provenance audit, and fresh runs."""

import hashlib
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory

from . import property_ir


def _positive_int(value):
    return type(value) is int and value > 0


def _array(value, name):
    if not isinstance(value, list):
        raise ValueError(f"{name} must be an array")
    return value


def _read_json(path):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)


def _property(record):
    checkpoint = record["checkpoint"]
    cutpoints = record["cutpoints"]
    types = {point["signal"]: point["width"] for point in cutpoints}
    spec = property_ir.compile_property(
        record["property"],
        types,
        filename=checkpoint,
        default_sampling=record["sampling_phase"],
    )
    if len(spec["assertions"]) != 1 or spec["covers"]:
        raise ValueError(f"{checkpoint}: expected one expanded assertion target")
    live = {spec["assertions"][0]["root"]}
    for index in reversed(property_ir.order(spec["nodes"])):
        if index in live:
            live.update(spec["nodes"][index]["args"])
    reads = {
        (node["phase"], node["name"], node["width"])
        for index, node in enumerate(spec["nodes"])
        if index in live and node["op"] == "signal"
    }
    declared = {(p["phase"], p["signal"], p["width"]) for p in cutpoints}
    if declared != reads or len(declared) != len(cutpoints):
        raise ValueError(f"{checkpoint}: cutpoints do not match the live Property IR")
    return spec


def _rtl_bytes(root, record):
    relative = Path(record["rtl"]["path"])
    path = (root / relative).resolve()
    if relative.is_absolute() or not path.is_relative_to(root.resolve()):
        raise ValueError(
            f"{record['checkpoint']}: RTL path must stay within the bundle"
        )
    if relative != Path(record["instance"] + ".sv"):
        raise ValueError(
            f"{record['checkpoint']}: expected the bundled top-level SV file"
        )
    source = path.read_bytes()
    if hashlib.sha256(source).hexdigest() != record["rtl"]["sha256"]:
        raise ValueError(f"{record['checkpoint']}: RTL SHA-256 mismatch")
    return source


def load_manifest(root):
    """Load bundled targets by checkpoint, checking RTL and compiling live IR."""
    root = Path(root)
    manifest = _read_json(root / "manifest.json")
    property_ir.fields(manifest, "schema_version targets")
    if type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1:
        raise ValueError("unsupported manifest schema_version")
    required = {
        (module, phase)
        for module in ("Dispatch", "Rename")
        for phase in ("before_edge", "after_edge")
    }
    seen = set()
    records = {}
    for record in _array(manifest["targets"], "manifest targets"):
        property_ir.fields(
            record,
            "checkpoint instance module rtl availability sampling_phase "
            "execution tool_versions limits cutpoints property property_ir_sha256 fault",
        )
        checkpoint = record["checkpoint"]
        module_phase = record["module"], record["sampling_phase"]
        if (
            not all(isinstance(value, str) for value in module_phase)
            or module_phase not in required
            or module_phase in seen
        ):
            raise ValueError(
                f"{checkpoint}: unexpected or duplicate module/phase {module_phase}"
            )
        seen.add(module_phase)
        if (
            not isinstance(checkpoint, str)
            or not checkpoint.startswith(record["module"].lower() + ".")
            or record["instance"] != record["module"].lower() + "_mini"
            or record["availability"] != "bundled_minimal_runnable"
        ):
            raise ValueError(
                f"{checkpoint}: invalid bundled target identity or availability"
            )
        if checkpoint in records:
            raise ValueError(f"duplicate checkpoint: {checkpoint}")
        execution = record["execution"]
        property_ir.fields(
            execution, "mode depth initial_scope reset_cycles assumptions"
        )
        if (
            not _positive_int(execution["reset_cycles"])
            or execution["initial_scope"] != "all"
        ):
            raise ValueError(
                f"{checkpoint}: expected explicit reset prefix from all initial states"
            )
        mode = "step" if record["sampling_phase"] == "before_edge" else "bmc"
        if (
            execution["mode"] != mode
            or not _positive_int(execution["depth"])
            or mode == "step"
            and execution["depth"] != 1
            or not isinstance(execution["assumptions"], str)
            or not execution["assumptions"].strip()
        ):
            raise ValueError(f"{checkpoint}: invalid execution scope")
        limits, tools = record["limits"], record["tool_versions"]
        property_ir.fields(limits, "timeout_ms max_memory_mb threads")
        property_ir.fields(tools, "picker yosys uclean z3")
        if not all(map(_positive_int, limits.values())) or limits["threads"] != 1:
            raise ValueError(f"{checkpoint}: expected positive limits and one thread")
        if not all(
            isinstance(value, str) and value.strip() for value in tools.values()
        ):
            raise ValueError(f"{checkpoint}: missing tool version")
        property_ir.fields(record["rtl"], "path sha256")
        source = _rtl_bytes(root, record)
        _inject_fault(source, record)
        for point in _array(record["cutpoints"], f"{checkpoint}: cutpoints"):
            property_ir.fields(point, "phase signal width")
            if (
                not isinstance(point["phase"], str)
                or not isinstance(point["signal"], str)
                or not _positive_int(point["width"])
            ):
                raise ValueError(f"{checkpoint}: invalid cutpoint")
        phases = {point["phase"] for point in record["cutpoints"]}
        expected_phases = (
            {"before_edge"} if mode == "step" else {"before_edge", "after_edge"}
        )
        if phases != expected_phases:
            raise ValueError(f"{checkpoint}: invalid cutpoint sampling phases")
        try:
            spec = _property(record)
        except SyntaxError as exc:
            raise ValueError(f"{checkpoint}: invalid property syntax") from exc
        digest = hashlib.sha256(property_ir.to_json(spec).encode()).hexdigest()
        if digest != record["property_ir_sha256"]:
            raise ValueError(f"{checkpoint}: Property IR SHA-256 mismatch")
        records[checkpoint] = record
    missing = required - seen
    if missing:
        raise ValueError(f"missing module/phase targets: {sorted(missing)}")
    return records


def _inject_fault(source, record):
    fault = record["fault"]
    property_ir.fields(fault, "replace with")
    if not all(isinstance(value, str) for value in fault.values()):
        raise ValueError(f"{record['checkpoint']}: fault replacement must be text")
    old, new = fault["replace"].encode(), fault["with"].encode()
    if old == new or not old or source.count(old) != 1:
        raise ValueError(
            f"{record['checkpoint']}: expected exactly one distinct RTL fault site"
        )
    return source.replace(old, new, 1)


def load_missing_materials(root):
    """Load the required external material inventory by material ID."""
    manifest = _read_json(Path(root) / "missing_materials.json")
    property_ir.fields(manifest, "schema_version materials")
    if type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1:
        raise ValueError("unsupported missing-materials schema_version")
    records = {}
    for record in _array(manifest["materials"], "missing materials"):
        property_ir.fields(record, "id availability description authorized_acquisition")
        acquisition = record["authorized_acquisition"]
        property_ir.fields(acquisition, "method instructions")
        identifier = record["id"]
        if (
            not all(
                isinstance(text, str) and text.strip()
                for text in (
                    identifier,
                    record["description"],
                    acquisition["method"],
                    acquisition["instructions"],
                )
            )
            or record["availability"] != "external_authorized_required"
        ):
            raise ValueError(f"invalid missing material: {identifier!r}")
        if identifier in records:
            raise ValueError(f"duplicate missing material: {identifier}")
        records[identifier] = record
    required = {
        "xiangshan_dispatch_rtl",
        "xiangshan_rename_rtl",
        "private_snapshots",
        "historical_raw_logs",
    }
    missing = required - records.keys()
    if missing:
        raise ValueError(f"missing material records: {', '.join(sorted(missing))}")
    return records


def _binding(record):
    return {
        "checkpoint": record["checkpoint"],
        "instance": record["instance"],
        "expanded_target": "assert_0",
        "rtl_sha256": record["rtl"]["sha256"],
        "property_ir_sha256": record["property_ir_sha256"],
    }


def import_historical_report(root, report_path):
    """Audit sanitized historical bindings. No historical result is returned."""
    report = _read_json(Path(report_path))
    property_ir.fields(report, "schema_version import_validation_only totals entries")
    if (
        type(report["schema_version"]) is not int
        or report["schema_version"] != 1
        or report["import_validation_only"] is not True
    ):
        raise ValueError(
            "historical reports require schema_version 1 and import_validation_only: true"
        )
    records = load_manifest(root)
    ledgers = {
        key: []
        for key in (
            "unbound",
            "manual_intervention",
            "arbitrary_initial_state",
            "stale_cache",
        )
    }
    claims = {}
    for entry in _array(report["entries"], "historical entries"):
        property_ir.fields(
            entry,
            "id",
            "binding binding_ref reset_cycles manual_intervention cached_artifact "
            "historical_verdict historical_elapsed_ms",
        )
        identifier = entry["id"]
        if not isinstance(identifier, str) or not identifier or identifier in claims:
            raise ValueError(
                f"invalid or duplicate historical entry id: {identifier!r}"
            )
        if "binding" in entry:
            property_ir.fields(
                entry["binding"],
                "checkpoint instance expanded_target rtl_sha256 property_ir_sha256",
            )
            if not all(isinstance(value, str) for value in entry["binding"].values()):
                raise ValueError(f"{identifier}: binding fields must be strings")
        for flag in ("manual_intervention", "cached_artifact"):
            if flag in entry and type(entry[flag]) is not bool:
                raise ValueError(f"{identifier}: {flag} must be boolean")
        if "historical_verdict" in entry and not isinstance(
            entry["historical_verdict"], str
        ):
            raise ValueError(f"{identifier}: historical_verdict must be text")
        if "historical_elapsed_ms" in entry:
            elapsed = entry["historical_elapsed_ms"]
            if (
                type(elapsed) not in (int, float)
                or elapsed < 0
                or type(elapsed) is float
                and not math.isfinite(elapsed)
            ):
                raise ValueError(
                    f"{identifier}: historical_elapsed_ms must be finite and nonnegative"
                )
        claims[identifier] = entry

    bound = {}
    for identifier, entry in claims.items():
        binding = entry.get("binding", {})
        if "binding_ref" in entry:
            reference = entry["binding_ref"]
            if (
                binding
                or not isinstance(reference, str)
                or not claims.get(reference, {}).get("binding")
            ):
                raise ValueError(f"{identifier}: invalid historical binding_ref")
            binding = claims[reference]["binding"]
        record = records.get(binding.get("checkpoint"))
        has_binding = record is not None and binding == _binding(record)
        reset_cycles = entry.get("reset_cycles", 0)
        if type(reset_cycles) is not int or reset_cycles < 0:
            raise ValueError(
                f"{identifier}: reset_cycles must be a nonnegative integer"
            )
        reasons = {
            "unbound": not has_binding,
            "manual_intervention": entry.get("manual_intervention", False),
            "arbitrary_initial_state": reset_cycles == 0,
            "stale_cache": entry.get("cached_artifact", False)
            or "historical_elapsed_ms" in entry,
        }
        for ledger, excluded in reasons.items():
            if excluded:
                ledgers[ledger].append(identifier)
        if not any(reasons.values()):
            if "binding_ref" in entry or record["checkpoint"] in bound.values():
                raise ValueError(
                    f"{identifier}: duplicate historical claim for expanded target"
                )
            bound[identifier] = record["checkpoint"]

    totals = {
        "checkpoints": len(set(bound.values())),
        "instances": len({records[key]["instance"] for key in bound.values()}),
        "expanded_targets": len(bound),
    }
    property_ir.fields(report["totals"], "checkpoints instances expanded_targets")
    for name, actual in totals.items():
        claimed = report["totals"][name]
        if type(claimed) is not int or claimed != actual:
            raise ValueError(f"{name} mismatch: reported {claimed!r}, bound {actual}")
    return dict(
        import_validation_only=True, totals=totals, bound=bound, ledgers=ledgers
    )


def run_regression(root, checkpoint, *, inject_fault=False):
    """Rebuild one bundled target in a new workspace and verify it with Z3."""
    root = Path(root)
    record = load_manifest(root)[checkpoint]
    source = _rtl_bytes(root, record)
    if inject_fault:
        source = _inject_fault(source, record)
    limits = record["limits"]
    with TemporaryDirectory(prefix="picker-b02-") as directory:
        workspace = Path(directory)
        rtl = workspace / Path(record["rtl"]["path"]).name
        rtl.write_bytes(source)
        request = workspace / "request.json"
        request.write_text(
            json.dumps(dict(record, source_name=rtl.name)), encoding="utf-8"
        )
        env = dict(
            os.environ,
            XDG_CACHE_HOME=str(workspace / "cache"),
            PYTHONDONTWRITEBYTECODE="1",
            RAYON_NUM_THREADS=str(limits["threads"]),
            OMP_NUM_THREADS=str(limits["threads"]),
        )
        # Bound the whole export/verify job, including descendants of Picker.
        command = [
            sys.executable,
            "-c",
            (
                "import sys; from template.formal.benchmark_regression import _run_worker; "
                "_run_worker(sys.argv[1])"
            ),
            str(request),
        ]
        with subprocess.Popen(
            command,
            cwd=Path(__file__).resolve().parents[2],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        ) as worker:
            try:
                stdout, stderr = worker.communicate(timeout=limits["timeout_ms"] / 1000)
            except subprocess.TimeoutExpired:
                os.killpg(worker.pid, signal.SIGKILL)
                worker.communicate()
                raise TimeoutError(
                    f"{checkpoint}: exceeded {limits['timeout_ms']} ms"
                ) from None
        if worker.returncode:
            raise RuntimeError(
                f"{checkpoint}: fresh run failed ({worker.returncode}):\n{stderr}"
            )
    return dict(
        json.loads(stdout),
        provenance="fresh_rebuild",
        checkpoint=checkpoint,
        injected_fault=inject_fault,
        rtl_sha256=hashlib.sha256(source).hexdigest(),
        limits=limits,
    )


def _run_worker(request):
    import resource

    request = Path(request)
    workspace = request.parent
    record = _read_json(request)
    limits = record["limits"]
    memory = limits["max_memory_mb"] * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))

    import z3

    from . import uclean_z3

    z3.set_param("smt.threads", limits["threads"])
    templates = Path(__file__).resolve().parents[1]
    output = workspace / "export"
    export = subprocess.run(
        [
            "picker",
            "export",
            record["source_name"],
            "--sname",
            record["instance"],
            "--formal-backend",
            "uclean",
            "--formal-clock",
            "clk",
            "--sdir",
            str(templates),
            "--tdir",
            str(output),
            "--autobuild",
            "false",
            "--build-threads",
            str(limits["threads"]),
        ],
        cwd=workspace,
        capture_output=True,
        text=True,
    )
    if export.returncode:
        raise RuntimeError(export.stdout + export.stderr)
    # Run the generated formal build step without compiling the simulator.
    package = output / ("UT_" + record["instance"])
    subprocess.run(
        [
            sys.executable,
            "python/uclean_export.py",
            "--build-config",
            "mk/uclean-build.config",
            "--out",
            str(package),
        ],
        cwd=output,
        stdout=sys.stderr,
        check=True,
    )
    metadata_path = package / "uclean-export.json"
    metadata = _read_json(metadata_path)
    source = workspace / record["source_name"]
    expected_source = dict(
        path=source.name, sha256=hashlib.sha256(source.read_bytes()).hexdigest()
    )
    if (
        metadata["top"] != record["instance"]
        or metadata["clock"] != "clk"
        or metadata["build"]["dependencies"] != [expected_source]
    ):
        raise ValueError(
            f"{record['checkpoint']}: exported top, clock or source binding mismatch"
        )
    spec = _property(record)
    execution = {
        key: value for key, value in record["execution"].items() if key != "assumptions"
    }
    report = uclean_z3.verify(
        package, spec, timeout_ms=limits["timeout_ms"], **execution
    )
    if report["property_digest"] != record["property_ir_sha256"] or [
        target["name"] for target in report["targets"]
    ] != ["assert_0"]:
        raise ValueError(
            f"{record['checkpoint']}: verified Property IR binding mismatch"
        )
    print(
        json.dumps(
            dict(
                report,
                clock=metadata["clock"],
                tool_versions=dict(
                    metadata["build"]["tools"], z3=z3.get_full_version()
                ),
            )
        )
    )
