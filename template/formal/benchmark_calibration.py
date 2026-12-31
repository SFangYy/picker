"""Versioned, calibration-only fixtures and old/new formal comparisons."""

from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory


FIXTURES = Path(__file__).resolve().parents[2] / "test/data/benchmarks/b01_calibration"
_EXTERNAL_SQ = "b01.sq.xiangshan"
_EXTERNAL_STATUS = "external_unavailable_in_repo"
_GRANT_SCOPE = {
    "lsb_priority": "grant == (request & (~request + 1))",
    "grant_requires_request": "(grant & ~request) == 0",
    "one_hot_nonzero": "request != 0 implies exactly one bit in grant",
}
_SQ_ID = "b01.sq.mini"
_SQ_KIND = "standalone_independent_reference"
_SQ_SLOTS = tuple(range(1, 8))
_SQ_FIELDS = {"first_flag": 1, "second_flag": 1, "value": 6}
_SQ_PHASES = dict.fromkeys(
    ("sqTailPtr_*", "io_fromRename_req[0..6]", "io_fromRename_respStartPtr[1..7]"),
    "before_edge",
)
_SQ_SCOPE = {
    "slots": list(_SQ_SLOTS),
    "store_flow": "valid && fuType[17]",
    "accumulation": "response[slot] == (tail + count(StoreFlow in requests[0:slot])) % 256",
    "pointer_encoding": "{first_flag, second_flag, value[5:0]}",
}
_GRANT_ID = "b01.grant"
_GRANT_PHASES = {"request": "before_edge", "grant": "after_edge"}
_BUILD_CONTRACTS = {
    _GRANT_ID: (
        "grant_arbiter.sv",
        "Grant",
        "clk",
        "rst",
        "BROKEN_GRANT",
        _GRANT_PHASES,
        _GRANT_SCOPE,
    ),
    _SQ_ID: (
        "sq_calibration_mini.sv",
        "sq_calibration_mini",
        "clock",
        "reset",
        "BROKEN_SQ_SLOT4",
        _SQ_PHASES,
        _SQ_SCOPE,
    ),
}
_ALIGNMENT_TYPES = {
    "rtl_sha256": str,
    "top_module": str,
    "clock": str,
    "defines": list,
    "params": dict,
    "reset": dict,
    "sampling_phase": dict,
    "cycle_window": dict,
    "predicate_scope": dict,
}


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate B01 manifest key: {key}")
        result[key] = value
    return result


def _verified_source(root, name, digest):
    source = root / name
    if not source.is_file() or source.is_symlink():
        raise ValueError(f"Missing or non-local B01 RTL source: {name}")
    data = source.read_bytes()
    if sha256(data).hexdigest() != digest:
        raise ValueError(f"Source SHA-256 mismatch: {name}")
    return data


def load_manifest(root=FIXTURES):
    """Load the B01 manifest and verify every declared RTL source."""
    root = Path(root)
    manifest = json.loads(
        (root / "manifest.json").read_text(encoding="utf-8"),
        object_pairs_hook=_unique_keys,
    )
    if not isinstance(manifest, dict) or any(
        type(manifest.get(key)) is not int or manifest[key] != 1
        for key in ("schema_version", "fixture_version")
    ):
        raise ValueError("Unsupported B01 manifest version")
    if any(
        manifest.get(flag) is not True
        for flag in ("calibration_only", "excluded_from_blind_test")
    ):
        raise ValueError(
            "B01 must be calibration-only and excluded from the blind test"
        )
    sources = manifest.get("sources")
    if (
        not isinstance(sources, dict)
        or not sources
        or any(not re.fullmatch(r"[a-z_0-9]+\.sv", name) for name in sources)
        or set(sources) != {source.name for source in root.glob("*.sv")}
    ):
        raise ValueError("B01 manifest must list every local RTL source")
    for name, digest in sources.items():
        _verified_source(root, name, digest)
    provenance_diagnostics(manifest)
    benchmarks = manifest.get("benchmarks")
    if not isinstance(benchmarks, dict) or benchmarks.keys() != _BUILD_CONTRACTS.keys():
        raise ValueError("Unexpected or missing B01 benchmark records")
    if sources.keys() != {build[0] for build in _BUILD_CONTRACTS.values()}:
        raise ValueError("Unexpected or missing B01 RTL sources")
    for benchmark_id, build in _BUILD_CONTRACTS.items():
        source, top, clock, reset, fault, phases, scope = build
        expected = {
            "source": source,
            "top_module": top,
            "clock": clock,
            "variants": {"good": [], "fault": [fault]},
            "params": {},
            "reset": {
                "signal": reset,
                "kind": "synchronous",
                "edge": 1,
                "asserted": 1,
                "after": 0,
                "pre_reset_state": "unconstrained",
            },
            "cycle_window": {"first": 2, "last": 4},
            "sampling_phase": phases,
            "predicate_scope": scope,
        }
        benchmark = benchmarks[benchmark_id]
        if not isinstance(benchmark, dict):
            raise ValueError(f"Invalid B01 benchmark record: {benchmark_id}")
        for key, value in expected.items():
            if json.dumps(benchmark.get(key), sort_keys=True) != json.dumps(
                value, sort_keys=True
            ):
                raise ValueError(f"B01 {benchmark_id} manifest drift: {key}")
    return manifest


def provenance_diagnostics(manifest):
    """Report the missing upstream assertions without substituting local checks."""
    archives = manifest.get("archives")
    if not isinstance(archives, dict) or archives.keys() != {_EXTERNAL_SQ, _SQ_ID}:
        raise ValueError(
            "B01 requires separate external SQ provenance and standalone archive records"
        )
    archive = archives[_EXTERNAL_SQ]
    required = {
        "version_kind": "external_target",
        "source_commit": "e716c7658",
        "top_module": "LsqEnqCtrl",
        "rtl_sha256": None,
        "assertion_count": 49,
        "original_49_assertions_status": _EXTERNAL_STATUS,
        "verified_external_assertions_sha256": None,
    }
    if (
        not isinstance(archive, dict)
        or "source" in archive
        or any(
            field not in archive or archive[field] != value
            for field, value in required.items()
        )
        or not archive.get("port_list")
        or not archive.get("assertions_provenance")
    ):
        raise ValueError(
            "Invalid external SQ provenance for the unavailable XiangShan archive"
        )
    standalone = archives[_SQ_ID]
    if (
        not isinstance(standalone, dict)
        or standalone.get("version_kind") != _SQ_KIND
        or standalone.get("benchmark_id") != _SQ_ID
        or standalone.get("assertion_count") != 49
        or not standalone.get("assertions_provenance")
        or any(
            key.startswith(("verified_external_", "original_49_")) for key in standalone
        )
    ):
        raise ValueError("Invalid standalone SQ provenance archive")
    return (
        {
            "benchmark_id": _EXTERNAL_SQ,
            "code": _EXTERNAL_STATUS,
            "artifact": "original_49_assertions",
            "verified_sha256": None,
        },
    )


def assert_not_in_blind_test(blind_ids):
    """Reject benchmark, archive and variant IDs in the reserved B01 namespace."""
    overlap = sorted(
        {name for name in blind_ids if name == "b01" or name.startswith("b01.")}
    )
    if overlap:
        raise ValueError(f"B01 calibration IDs in blind test: {', '.join(overlap)}")


def run_spec(manifest, benchmark_id, variant):
    """Describe one build and comparison contract from a loaded manifest."""
    benchmark = manifest["benchmarks"][benchmark_id]
    spec = {
        field: benchmark[field]
        for field in _ALIGNMENT_TYPES
        if field not in ("rtl_sha256", "defines")
    }
    spec.update(
        rtl_sha256=manifest["sources"][benchmark["source"]],
        defines=benchmark["variants"][variant],
    )
    return deepcopy(spec)


def verify_same_source_alignment(old_run, new_run):
    """Reject missing or different build, timing, reset or predicate contracts."""
    for field, expected_type in _ALIGNMENT_TYPES.items():
        old, new = old_run.get(field), new_run.get(field)
        if type(old) is not expected_type or type(new) is not expected_type:
            raise ValueError(f"B01 alignment: missing or invalid {field}")
        if json.dumps(old, sort_keys=True) != json.dumps(new, sort_keys=True):
            raise ValueError(f"B01 alignment mismatch: {field}")
    if not re.fullmatch(r"[a-f0-9]{64}", old_run["rtl_sha256"]):
        raise ValueError("B01 alignment: invalid rtl_sha256")
    for field in ("top_module", "clock", "sampling_phase", "predicate_scope"):
        if not old_run[field]:
            raise ValueError(f"B01 alignment: empty {field}")
    window = old_run["cycle_window"]
    if (
        window.keys() != {"first", "last"}
        or any(type(edge) is not int for edge in window.values())
        or not 1 <= window["first"] <= window["last"]
    ):
        raise ValueError("B01 alignment: invalid cycle_window")
    reset = old_run["reset"]
    if reset.keys() != {
        "signal",
        "kind",
        "edge",
        "asserted",
        "after",
        "pre_reset_state",
    }:
        raise ValueError("B01 alignment: incomplete reset")


@dataclass(frozen=True)
class Witness:
    edge: int
    expected: int
    actual: int
    inputs: tuple[dict[str, int], ...]
    slot: int | None = None


@dataclass(frozen=True)
class CalibrationResult:
    old_verdict: str
    new_verdict: str
    reference_verdict: str
    equivalent: tuple
    reference_cases: int
    witness: Witness | None = None


@dataclass(frozen=True)
class SqCalibrationResult(CalibrationResult):
    version_kind: str = _SQ_KIND
    expanded_assertions: int = 0
    failing_slots: tuple[int, ...] = ()
    diagnostics: tuple[dict, ...] = ()
    old_slot_verdicts: dict[int, str] = field(default_factory=dict)
    new_slot_verdicts: dict[int, str] = field(default_factory=dict)


def _export_word(root, name, spec):
    import uclean

    # Use one checked byte snapshot and one property-free export for both styles.
    source = _verified_source(Path(root), name, spec["rtl_sha256"])
    with TemporaryDirectory(prefix="picker-b01-") as scratch:
        work = Path(scratch)
        (work / name).write_bytes(source)
        target = work / "export"
        package = target / f"UT_{spec['top_module']}"
        command = [
            "picker",
            "export",
            name,
            "--sdir",
            str(Path(__file__).resolve().parents[1]),
            "--tdir",
            str(target),
            "--sname",
            spec["top_module"],
            "--formal-backend",
            "uclean",
            "--formal-clock",
            spec["clock"],
            "--build-threads",
            "2",
        ]
        for define in spec["defines"]:
            command.extend(("--rtl-define", define))
        for parameter, value in spec["params"].items():
            command.extend(("--rtl-param", f"{parameter}={value}"))
        process = subprocess.run(
            command, cwd=work, capture_output=True, text=True, timeout=120
        )
        if process.returncode:
            raise RuntimeError(
                f"Picker export failed: {process.stdout}{process.stderr}"
            )
        metadata = json.loads(
            (package / "uclean-export.json").read_text(encoding="utf-8")
        )
        word = uclean.export_word_smt(package / metadata["model"])
        if word["outcome"] != "success":
            raise RuntimeError(
                f"uClean WordModel SMT export failed: {word['diagnostics']}"
            )
        return word


class _WordTrace:
    def __init__(self, word, pins, spec, *, reset_trace):
        import z3

        self.solver = z3.Solver()
        self.solver.set(timeout=30000)
        self.frames = {}
        reset = spec["reset"]
        edges = range(1, spec["cycle_window"]["last"] + 1) if reset_trace else (2,)
        state_width, input_width = word["state"]["width"], word["inputs"]["width"]
        bindings = {"s0": z3.BitVec("s0", state_width)}
        script = [word["smt2"]]
        for index, edge in enumerate(edges):
            before, after, inputs = f"s{index}", f"s{index + 1}", f"i{index}"
            bindings[after] = z3.BitVec(after, state_width)
            bindings[inputs] = z3.BitVec(inputs, input_width)
            script.append(f"(assert (trans {before} {inputs} {after}))")
            frame = self.frames[edge] = {}
            for pin, phase in pins.items():
                signal = word["signals"][pin]
                symbol = signal["smt"]["observation"]
                key = f"pin_{index}_{len(frame)}"
                bindings[key] = frame[pin] = z3.BitVec(key, signal["width"])
                state = before if phase == "before_edge" else after
                script.append(f"(assert (= {key} ({symbol} {state} {inputs})))")
            level = reset["asserted"] if edge == reset["edge"] else reset["after"]
            self.solver.add(frame[reset["signal"]] == level)
        self.solver.add(z3.parse_smt2_string("\n".join(script), decls=bindings))

    def model(self, *conditions):
        import z3

        # Queries are independent: a previous proof or replay cannot narrow the next one.
        status = self.solver.check(*conditions)
        if status == z3.unknown:
            raise RuntimeError(
                f"B01 Z3 query inconclusive: {self.solver.reason_unknown()}"
            )
        return self.solver.model() if status == z3.sat else None


def _check_equivalence(z3, old, new):
    solver = z3.Solver()
    solver.set(timeout=30000)
    for name, reference in old.items():
        if solver.check(z3.Xor(reference, new[name])) != z3.unsat:
            raise ValueError(f"B01 predicate_scope inequivalence: {name}")
    return tuple(old)


def _calibration_inputs(root, benchmark_id, variant, widths):
    manifest = load_manifest(root)
    spec = run_spec(manifest, benchmark_id, variant)
    phases = (
        spec["sampling_phase"]
        if benchmark_id == _GRANT_ID
        else dict.fromkeys(widths, "before_edge")
    )
    reset = spec["reset"]["signal"]
    pins = {
        **phases,
        reset: "before_edge",
    }
    word = _export_word(root, manifest["benchmarks"][benchmark_id]["source"], spec)
    for name, width in {**widths, reset: 1}.items():
        signal = word["signals"].get(name)
        if (
            signal is None
            or signal["width"] != width
            or not signal["smt"]["observation"]
        ):
            raise ValueError(f"B01 WordModel pin missing or wrong width: {name}")
    return manifest, spec, pins, word


def _grant_reference(request):
    """Select the first asserting lane in priority order, using Python integers."""
    return next((1 << lane for lane in range(6) if request & (1 << lane)), 0)


def _grant_predicates(z3, frame):
    request, grant = frame["request"], frame["grant"]
    table = z3.And(
        *(
            z3.Implies(request == value, grant == _grant_reference(value))
            for value in range(64)
        )
    )
    compact = z3.And(
        grant == (request & (~request + 1)),
        (grant & ~request) == 0,
        z3.Implies(request != 0, z3.And(grant != 0, (grant & (grant - 1)) == 0)),
    )
    return {"grant": table}, {"grant": compact}


def _property_verdicts(z3, bounded, active, step, predicates):
    verdicts = ({}, {})
    failures = ({}, {})
    for edge in active:
        for style, checks in enumerate(predicates(z3, bounded.frames[edge])):
            for key, check in checks.items():
                if key not in verdicts[style]:
                    model = bounded.model(z3.Not(check))
                    if model is not None:
                        failures[style][key] = edge, model
                        verdicts[style][key] = "COUNTEREXAMPLE"
    for style, checks in enumerate(predicates(z3, step.frames[2])):
        for key, check in checks.items():
            if key not in verdicts[style]:
                if step.model(z3.Not(check)) is not None:
                    raise RuntimeError(
                        f"B01 check {key} passed the window but failed the arbitrary-state proof"
                    )
                verdicts[style][key] = "PROVED"
    return verdicts, failures


def run_arbiter(variant="good", *, root=FIXTURES):
    """Compare priority-table and bitwise properties on the same Grant WordModel."""
    import z3

    widths = {"request": 6, "grant": 6}
    _, spec, pins, word = _calibration_inputs(root, _GRANT_ID, variant, widths)
    free = {name: z3.BitVec(name, width) for name, width in widths.items()}
    equivalent = _check_equivalence(z3, *_grant_predicates(z3, free))
    bounded = _WordTrace(word, pins, spec, reset_trace=True)
    if bounded.model(bounded.frames[1]["grant"] != 0) is not None:
        raise RuntimeError("B01 Grant reset did not clear grant at edge 1")
    step = _WordTrace(word, pins, spec, reset_trace=False)
    active = range(spec["cycle_window"]["first"], spec["cycle_window"]["last"] + 1)
    (old_checks, new_checks), (_, failures) = _property_verdicts(
        z3, bounded, active, step, _grant_predicates
    )
    old, new = old_checks["grant"], new_checks["grant"]
    failure = failures.get("grant")

    # Exhaust the six-bit domain against the actual RTL independently of either predicate.
    mismatches = set()
    for edge in active:
        frame = bounded.frames[edge]
        for request in range(64):
            observed = bounded.model(frame["request"] == request)
            if observed is None:
                raise RuntimeError(
                    f"B01 Grant stimulus is unreachable: edge {edge}, request {request}"
                )
            if observed.eval(frame["grant"]).as_long() != _grant_reference(request):
                mismatches.add((edge, request))
    witness = None
    if failure:
        edge, model = failure
        stimulus = tuple(
            {name: model.eval(frame[name]).as_long() for name in ("rst", "request")}
            for frame in list(bounded.frames.values())[:edge]
        )
        request = stimulus[-1]["request"]
        if (edge, request) not in mismatches:
            raise RuntimeError("B01 Grant reference did not confirm the counterexample")
        witness = Witness(
            edge,
            _grant_reference(request),
            model.eval(bounded.frames[edge]["grant"]).as_long(),
            stimulus,
        )
    reference = "COUNTEREXAMPLE" if mismatches else "PROVED"
    if old != new or new != reference:
        raise RuntimeError("B01 Grant property and reference verdicts disagree")
    return CalibrationResult(old, new, reference, equivalent, 64, witness)


def _request_pin(index, field):
    return f"io_fromRename_req_{index}_{field}"


def _response_prefix(slot):
    return f"io_fromRename_respStartPtr_{slot}_sqIdx"


def _sq_port_widths():
    widths = {}
    for index in range(7):
        widths[_request_pin(index, "valid")] = 1
        widths[_request_pin(index, "bits_fuType")] = 18
    for prefix in ("sqTailPtr", *map(_response_prefix, _SQ_SLOTS)):
        widths.update(
            {f"{prefix}_{field}": width for field, width in _SQ_FIELDS.items()}
        )
    return widths


def _pointer_parts(frame, prefix):
    return [frame[f"{prefix}_{field}"] for field in _SQ_FIELDS]


def _sq_predicates(z3, frame):
    tail = z3.Concat(*_pointer_parts(frame, "sqTailPtr"))
    stores = [
        z3.And(
            frame[_request_pin(index, "valid")] == 1,
            z3.Extract(17, 17, frame[_request_pin(index, "bits_fuType")]) == 1,
        )
        for index in range(7)
    ]
    expanded, compact = {}, {}
    expected = tail
    for slot, store in enumerate(stores, start=1):
        actual = z3.Concat(*_pointer_parts(frame, _response_prefix(slot)))
        expected = expected + z3.If(store, z3.BitVecVal(1, 8), z3.BitVecVal(0, 8))
        compact[slot] = actual == expected

        # Seven guarded checks per slot: exact counts 0..5, then 6 or 7.
        # These are B01's own guards, derived from the documented contract.
        prefix = [(flag, 1) for flag in stores[:slot]]
        guards = [
            z3.Implies(z3.PbEq(prefix, count), actual == tail + count)
            for count in range(6)
        ]
        guards.append(
            z3.Implies(
                z3.PbGe(prefix, 6),
                actual
                == tail
                + z3.If(z3.PbEq(prefix, 7), z3.BitVecVal(7, 8), z3.BitVecVal(6, 8)),
            )
        )
        expanded[slot] = guards
    return expanded, compact


def _sq_checks(z3, frame):
    expanded, compact = _sq_predicates(z3, frame)
    return {slot: z3.And(*guards) for slot, guards in expanded.items()}, compact


def _sq_reference(frame, slot):
    """Evaluate a concrete checkpoint using Python counts and unsigned remainder."""
    first, second, value = _pointer_parts(frame, "sqTailPtr")
    stores = sum(
        frame[_request_pin(index, "valid")] == 1
        and frame[_request_pin(index, "bits_fuType")] & (1 << 17) != 0
        for index in range(slot)
    )
    return (128 * first + 64 * second + value + stores) % 256


def _sq_actual(frame, slot):
    first, second, value = _pointer_parts(frame, _response_prefix(slot))
    return 128 * first + 64 * second + value


def _sq_reference_cases(bounded, active):
    failing_slots = set()
    for edge in active:
        frame = bounded.frames[edge]
        for mask in range(128):
            # Exercise both kinds of non-StoreFlow lane alongside the selected stores.
            conditions = []
            for index in range(7):
                store = bool(mask & (1 << index))
                valid = int(store or index % 2 == 0)
                fu_type = (1 << 17) if store or not valid else 1
                conditions.extend(
                    (
                        frame[_request_pin(index, "valid")] == valid,
                        frame[_request_pin(index, "bits_fuType")] == fu_type,
                    )
                )
            model = bounded.model(*conditions)
            if model is None:
                raise RuntimeError(
                    f"B01 SQ stimulus is unreachable: edge {edge}, mask {mask}"
                )
            concrete = {
                name: model.eval(value).as_long() for name, value in frame.items()
            }
            failing_slots.update(
                slot
                for slot in _SQ_SLOTS
                if _sq_reference(concrete, slot) != _sq_actual(concrete, slot)
            )
    return tuple(sorted(failing_slots))


def run_sq(variant="good", *, root=FIXTURES):
    """Compare the standalone SQ count guards and compact accumulation on one WordModel."""
    import z3

    widths = _sq_port_widths()
    manifest, spec, pins, word = _calibration_inputs(root, _SQ_ID, variant, widths)
    free = {name: z3.BitVec(name, width) for name, width in widths.items()}
    expanded, compact = _sq_predicates(z3, free)
    equivalent = _check_equivalence(
        z3, {slot: z3.And(*guards) for slot, guards in expanded.items()}, compact
    )
    bounded = _WordTrace(word, pins, spec, reset_trace=True)
    if (
        bounded.model(z3.Concat(*_pointer_parts(bounded.frames[2], "sqTailPtr")) != 0)
        is not None
    ):
        raise RuntimeError("B01 SQ reset did not clear the tail at edge 1")
    step = _WordTrace(word, pins, spec, reset_trace=False)
    active = range(spec["cycle_window"]["first"], spec["cycle_window"]["last"] + 1)
    (old_checks, new_checks), (_, failures) = _property_verdicts(
        z3, bounded, active, step, _sq_checks
    )
    failing_slots = _sq_reference_cases(bounded, active)
    if old_checks != new_checks or set(failures) != set(failing_slots):
        raise RuntimeError("B01 SQ property and reference slot verdicts disagree")
    reference = "COUNTEREXAMPLE" if failing_slots else "PROVED"

    witness = None
    if failures:
        slot = min(failures, key=lambda num: (failures[num][0], num))
        edge, model = failures[slot]
        concrete = {
            name: model.eval(value).as_long()
            for name, value in bounded.frames[edge].items()
        }
        if _sq_actual(concrete, slot) == _sq_reference(concrete, slot):
            raise RuntimeError("B01 SQ reference did not confirm the counterexample")
        stimulus = tuple(
            {
                name: model.eval(value).as_long()
                for name, value in bounded.frames[i].items()
                if name == "reset" or name.startswith("io_fromRename_req_")
            }
            for i in range(1, edge + 1)
        )
        witness = Witness(
            edge,
            _sq_reference(concrete, slot),
            _sq_actual(concrete, slot),
            stimulus,
            slot,
        )
    return SqCalibrationResult(
        reference,
        reference,
        reference,
        equivalent,
        128,
        witness,
        expanded_assertions=sum(map(len, expanded.values())),
        failing_slots=failing_slots,
        diagnostics=provenance_diagnostics(manifest),
        old_slot_verdicts=old_checks,
        new_slot_verdicts=new_checks,
    )
