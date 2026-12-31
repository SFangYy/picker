"""Compile Picker one-step properties into uClean's external Lean contracts."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

from . import property_ir

_PROOF = """import ExternalGoal
import Std.Tactic.BVDecide
open Model

theorem submitted : ExternalTarget := by
  unfold ExternalTarget
  intro s i {init_hypothesis}h
  {next_intro}simp (config := {{ zetaDelta := true }})
    [Model.step_eq_shared, Model.stepShared, Model.State.regs, UCLean.bvMux{extra_simp}] at *
  <;> bv_decide
"""

_INFIX = {
    "add": "+",
    "sub": "-",
    "mul": "*",
    "band": "&&&",
    "bor": "|||",
    "xor": "^^^",
    "shl": "<<<",
    "shr": ">>>",
    "and": "&&&",
    "or": "|||",
}
_ORDERING = {"lt": "lt", "le": "le", "gt": "lt", "ge": "le"}


def _prop(root):
    return f"({root} = 1#1)"


def _signal_term(node, signals, inputs, outputs, assumptions, inspected_words=None):
    name, phase = node["name"], node["phase"]
    signal = signals.get(name)
    if signal is None:
        raise ValueError(f"unknown WordModel signal {name!r}")
    if property_ir.value_type(signal) != property_ir.value_type(node):
        raise ValueError(f"WordModel width or signedness mismatch for {name!r}")
    if signal.get("unobservable_reason"):
        raise ValueError(f"cannot sample {name!r}: {signal['unobservable_reason']}")

    uses_next = phase == "next_before_edge"
    if uses_next and assumptions:
        raise ValueError("U04 assumptions cannot depend on next-cycle inputs")
    input_var = "i_next" if uses_next else "i"
    state = "s" if phase == "before_edge" else "next"
    if state == "next" and assumptions:
        state = "(Model.step s i).1"  # U04 binds `next` only in the statement.

    if name in inputs:
        return f"{input_var}.{inputs[name]}", uses_next, None
    if name in outputs:
        return (
            f"(Model.step {state} {input_var}).2.outputs.{outputs[name]}",
            uses_next,
            None,
        )
    if signal.get("kind") in ("register", "memory"):
        lsb = signal["smt"]["field"]["lsb"]
        if signal.get("reset") == "async":
            state = f"(Model.settle {state} {input_var}).1"
        return (
            f"BitVec.extractLsb' {lsb} {node['width']} {state}.regs",
            uses_next,
            None,
        )
    if inspected_words and name in inspected_words:
        word = inspected_words[name]
        driver_ref = word.get("driver", {}).get("op", {}).get("ref")
        if driver_ref and driver_ref in signals:
            target = signals[driver_ref]
            if (
                target.get("kind") in ("register", "memory")
                and target.get("width") == node["width"]
                and target.get("smt", {}).get("field")
            ):
                lsb = target["smt"]["field"]["lsb"]
                if target.get("reset") == "async":
                    state = f"(Model.settle {state} {input_var}).1"
                return (
                    f"BitVec.extractLsb' {lsb} {node['width']} {state}.regs",
                    uses_next,
                    None,
                )
        decl = word.get("lean", {}).get("declaration")
        if decl:
            return f"({decl} {state} {input_var})", uses_next, decl
    raise ValueError(f"unsupported Lean signal {name!r}")


def _expressions(
    ir, word_model, lean_interface, roots, *, assumptions=False, inspected_words=None
):
    order = property_ir.validate_property_ir(ir)
    nodes = ir["nodes"]
    used = set(roots)
    for ref in reversed(order):
        if ref in used:
            used.update(nodes[ref]["args"])
    inputs, outputs = (
        {port["name"]: port["lean_field"] for port in lean_interface[direction]}
        for direction in ("inputs", "outputs")
    )
    terms = []
    uses_next = False
    extra_defs = []
    for ref in order:
        if ref not in used:
            continue
        node = nodes[ref]
        op, width = node["op"], node["width"]
        args = [f"n{arg}" for arg in node["args"]]
        if op == "signal":
            term, needs_next, decl = _signal_term(
                node,
                word_model["signals"],
                inputs,
                outputs,
                assumptions,
                inspected_words=inspected_words,
            )
            uses_next |= needs_next
            if decl and decl not in extra_defs:
                extra_defs.append(decl)
        elif op == "const":
            term = f"{node['value'] % (1 << width)}#{width}"
        elif op in _INFIX:
            term = f"{args[0]} {_INFIX[op]} {args[1]}"
        elif op in ("eq", "ne"):
            symbol = "==" if op == "eq" else "!="
            term = f"BitVec.ofBool ({args[0]} {symbol} {args[1]})"
        elif op in _ORDERING:
            prefix = "s" if nodes[node["args"][0]]["signed"] else "u"
            left, right = reversed(args) if op in ("gt", "ge") else args
            term = f"BitVec.ofBool (BitVec.{prefix}{_ORDERING[op]} {left} {right})"
        elif op == "wrap":
            term = f"BitVec.extractLsb' 0 {width} {args[0]}"
        elif op == "mux":
            term = f"if {_prop(args[0])} then {args[1]} else {args[2]}"
        elif op in ("not", "invert"):
            term = f"~~~{args[0]}"
        elif op == "neg":
            term = f"-{args[0]}"
        else:
            raise ValueError(f"unsupported Lean operation {op!r}")
        terms.append(f"let n{ref} : BitVec {width} := {term}; ")
    body = "".join(terms) + (" ∧ ".join(_prop(f"n{r}") for r in roots) or "True")
    return body, uses_next, extra_defs


def _next_input_binding(next_inputs, lean_interface):
    ports = lean_interface["inputs"]
    if not isinstance(next_inputs, dict) or next_inputs.keys() != {
        p["name"] for p in ports
    }:
        raise ValueError("next_inputs must supply each WordModel input port")
    fields = []
    for port in ports:
        value = next_inputs[port["name"]]
        width = port["width"]
        if type(value) is not int or not 0 <= value < 1 << width:
            raise ValueError(
                f"next input {port['name']!r} must be an unsigned {width}-bit pattern"
            )
        fields.append(f"{port['lean_field']} := {value}#{width}")
    return "let i_next : Model.Inputs := { " + ", ".join(fields) + " }; "


def build_submission(
    ir,
    word_model,
    lean_interface,
    *,
    target=0,
    initial_scope="all",
    witness=None,
    candidate_finder=None,
    next_inputs=None,
    proof_override=None,
    inspected_words=None,
):
    """Build a U04 request for one assertion, using uClean query/inspect metadata."""
    if initial_scope not in ("all", "init"):
        raise ValueError(f"invalid initial_scope {initial_scope!r}")
    if type(target) is not int or not 0 <= target < len(ir["assertions"]):
        raise ValueError(f"invalid assertion target {target!r}")
    assumptions, _, assume_defs = _expressions(
        ir,
        word_model,
        lean_interface,
        [c["root"] for c in ir["assumes"]],
        assumptions=True,
        inspected_words=inspected_words,
    )
    statement, uses_next, stmt_defs = _expressions(
        ir,
        word_model,
        lean_interface,
        [ir["assertions"][target]["root"]],
        inspected_words=inspected_words,
    )
    extra_defs = list(dict.fromkeys([*assume_defs, *stmt_defs]))
    extra_simp = "".join(f", {decl}" for decl in extra_defs)
    request = {
        # U04's `o` has two sampling modes. Three-phase reads in the statement
        # use explicit step calls, independent of the choice of `o`.
        "sampling": "after_edge"
        if ir["default_sampling"] == "after_edge"
        else "before_edge",
        "initial_scope": initial_scope,
        "assumptions": assumptions,
        "statement": ("∀ (i_next : Model.Inputs), " if uses_next else "") + statement,
    }
    if witness is None:
        if next_inputs is not None:
            raise ValueError("next_inputs is only for a concrete witness")
        if candidate_finder is not None:
            raise ValueError("a named candidate_finder requires witness evidence")
        request["proof"] = _PROOF.format(
            init_hypothesis="h_init " if initial_scope == "init" else "",
            next_intro="intro i_next\n  " if uses_next else "",
            extra_simp=extra_simp,
        )
        if proof_override is not None:
            if not isinstance(proof_override, str) or not proof_override.strip():
                raise ValueError("proof_override must be inline Lean source")
            request["proof"] = proof_override
    else:
        if proof_override is not None:
            raise ValueError("proof_override cannot be combined with witness evidence")
        if not isinstance(witness, (list, tuple)) or not witness:
            raise ValueError("expected a nonempty sequence of witness steps")
        if uses_next:
            request["statement"] = (
                _next_input_binding(next_inputs, lean_interface) + statement
            )
        request.update(
            witness=deepcopy(list(witness)),
            candidate_finder=candidate_finder or "provided_witness",
        )
    return request


def _write_json(path, value):
    path.write_text(
        json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )


class _AuditError(ValueError):
    def __init__(self, report):
        self.diagnostics = report.get("diagnostics", [])
        messages = [
            d["message"] for d in self.diagnostics if d.get("severity") == "error"
        ]
        super().__init__("\n".join(messages) or str(report.get("error") or report))


def _require_success(report):
    if report.get("exit_code") != 0:
        raise _AuditError(report)
    return report


def _audit(uclean, model, request, directory, result, recheck):
    submission_path = directory / "submission.json"
    record_path = directory / "audit-record.json"
    _write_json(submission_path, request)
    record = _require_success(uclean.audit_external_goal(model, submission_path))
    expected = "PROVEN" if "proof" in request else "COUNTEREXAMPLE"
    if (
        record.get("verdict") != expected
        or record.get("verifier") != "lean_kernel"
        or record.get("cache") is not False
        or record.get("search") is not False
        or record.get("bindings", {}).get("submission") != request
    ):
        raise ValueError("unexpected uClean audit result")
    _write_json(record_path, record)
    if recheck:
        replay = _require_success(
            uclean.verify_audit_record(model, submission_path, record_path)
        )
        if replay != record:
            raise ValueError("cold replay returned a different audit record")
    result.update(
        verdict="PROVED" if expected == "PROVEN" else expected,
        audit_record=record,
        rechecked=recheck,
        verifier=record["verifier"],
        verification_mode=record["verification_mode"],
        witness=record["witness"],
        candidate_finder=record["candidate_finder"],
    )


def verify(
    package,
    property_fn_or_ir,
    *,
    engine="lean",
    initial_scope="all",
    default_sampling="before_edge",
    witness=None,
    candidate_finder=None,
    next_inputs=None,
    reset_cycles=0,
    proof_override=None,
    recheck=True,
    artifact_dir=None,
):
    """Return one result per assertion for a Picker export directory or metadata module.

    A Python function (or source string) is parsed by Property IR v1 without
    executing it. A supplied IR retains its own sampling declaration. Pass
    artifact_dir to retain the original submission and the raw uClean record.
    Supply U04 witness steps directly (optionally naming their source), or a
    zero-argument candidate_finder returning those steps. The kernel checks
    the trace through its last step and tests the assertion at that step.
    For a next_before_edge assertion, next_inputs gives the input port
    values immediately after the last witness step. Witness output maps use
    the reported U04 sampling, which is before_edge for next_before_edge IR.
    Assumptions may refer to the current and held-input phases. This engine
    audits assertions; it does not interpret covers or induction obligations.
    A proof_override replaces the proof file only; use trusted Lean source.
    The init scope starts from Model.init, which need not imply reset.
    To report a reset-reachable refutation, use initial_scope="init" and
    specify how many leading witness steps assert the active-high reset port.
    """
    import uclean

    if engine != "lean":
        raise ValueError('expected engine="lean"')
    if initial_scope not in ("all", "init"):
        raise ValueError(f"invalid initial_scope {initial_scope!r}")
    if type(reset_cycles) is not int or reset_cycles < 0:
        raise ValueError("expected nonnegative reset_cycles")
    package = getattr(package, "uclean_package", package)
    if hasattr(package, "model_path"):
        model, fingerprint = Path(package.model_path), package.build_fingerprint
    else:
        package = Path(package)
        if not (package / "uclean-export.json").is_file():
            package = package / "uclean_package"
        metadata = json.loads(
            (package / "uclean-export.json").read_text(encoding="utf-8")
        )
        model, fingerprint = package / metadata["model"], metadata["build_fingerprint"]
    word = _require_success(uclean.query_word_model(model))
    ir = property_fn_or_ir
    if not isinstance(ir, dict):
        signals = {
            name: {"width": s["width"], "signed": s["signed"]}
            for name, s in word["signals"].items()
        }
        ir = property_ir.compile_property(
            ir, signals, default_sampling=default_sampling
        )
    internal_names = sorted(
        {
            node["name"]
            for node in ir["nodes"]
            if node.get("op") == "signal"
            and word["signals"].get(node["name"], {}).get("kind") == "internal"
        }
    )
    inspected = _require_success(
        uclean.inspect(model, compact=True, signals=internal_names)
    )
    lean = inspected["lean"]
    inspected_words = inspected.get("signals", {}).get("words", {})
    digest = hashlib.sha256(property_ir.to_json(ir).encode()).hexdigest()
    results = []
    for target, assertion in enumerate(ir["assertions"]):
        result = {
            "target": target,
            "name": f"assert_{target}",
            "kind": "assert",
            "source_loc": assertion["source_loc"],
            "engine": engine,
            "model_fingerprint": fingerprint,
            "property_digest": digest,
            "default_sampling": ir["default_sampling"],
            "sampling": None,
            "initial_scope": initial_scope,
            "reset_cycles": reset_cycles,
            "reachability_scope": "arbitrary_state_one_step"
            if initial_scope == "all"
            else "initial_state_one_step",
            "verdict": "UNKNOWN",
            "audit_record": None,
            "rechecked": False,
            "candidate_finder": None,
            "verifier": None,
            "verification_mode": None,
            "witness": None,
            "reason": None,
            "diagnostics": [],
        }
        results.append(result)
        try:
            trace, finder = witness, candidate_finder
            if callable(finder):
                if trace is not None:
                    raise ValueError(
                        "supply either witness steps or a candidate_finder callback"
                    )
                trace = finder()
                if trace is None:
                    raise ValueError("candidate_finder returned no witness")
                finder = getattr(finder, "__name__", type(finder).__name__)
            request = build_submission(
                ir,
                word,
                lean,
                target=target,
                initial_scope=initial_scope,
                witness=trace,
                candidate_finder=finder,
                next_inputs=next_inputs,
                proof_override=proof_override,
                inspected_words=inspected_words,
            )
            result.update(
                submission=request,
                sampling=request["sampling"],
                candidate_finder=request.get("candidate_finder"),
            )
            if reset_cycles:
                steps = request.get("witness", [])
                if (
                    initial_scope != "init"
                    or len(steps) <= reset_cycles
                    or not any(
                        p["name"] == "reset" and p["width"] == 1 for p in lean["inputs"]
                    )
                    or any(
                        not isinstance(step, dict)
                        or not isinstance(step.get("inputs"), dict)
                        or step["inputs"].get("reset") != 1
                        for step in steps[:reset_cycles]
                    )
                ):
                    raise ValueError(
                        "reset_cycles requires an init witness with an active-high reset prefix and a later failing step"
                    )
            elif trace and len(trace) > 1:
                result["reachability_scope"] = (
                    "arbitrary_state_trace"
                    if initial_scope == "all"
                    else "initial_state_trace"
                )
            if artifact_dir is None:
                with TemporaryDirectory(prefix="picker-lean-") as directory:
                    _audit(uclean, model, request, Path(directory), result, recheck)
            else:
                directory = Path(mkdtemp(prefix="picker-lean-", dir=artifact_dir))
                result.update(
                    submission_path=str(directory / "submission.json"),
                    audit_record_path=str(directory / "audit-record.json"),
                )
                _audit(uclean, model, request, directory, result, recheck)
            if reset_cycles:
                result["reachability_scope"] = "reset_reachable_trace"
        except (OSError, RuntimeError, ValueError) as error:
            result["reason"] = str(error)
            if isinstance(error, _AuditError):
                result["diagnostics"] = error.diagnostics
    return results
