"""Compile Picker properties into uClean's external Lean contracts."""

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
    ir,
    word_model,
    lean_interface,
    roots,
    *,
    assumptions=False,
    inspected_words=None,
    ghosts=None,
    tuple_result=False,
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
        elif op == "ghost" and ghosts is not None:
            term = ghosts[node["name"]]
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
    body = (
        _tuple(f"n{r}" for r in roots)
        if tuple_result
        else (" ∧ ".join(_prop(f"n{r}") for r in roots) or "True")
    )
    return "".join(terms) + body, uses_next, extra_defs


def _input_fields(values, ports, *, label="inputs"):
    if not isinstance(values, dict) or values.keys() != {p["name"] for p in ports}:
        raise ValueError(f"{label} must supply each WordModel input port")
    fields = []
    for port in ports:
        value = values[port["name"]]
        width = port["width"]
        if type(value) is not int or not 0 <= value < 1 << width:
            raise ValueError(
                f"next input {port['name']!r} must be an unsigned {width}-bit pattern"
            )
        fields.append(f"{port['lean_field']} := {value}#{width}")
    return "{ " + ", ".join(fields) + " }"


def _input_literal(values, ports):
    return f"({_input_fields(values, ports)} : Model.Inputs)"


def _next_input_binding(next_inputs, lean_interface):
    fields = _input_fields(next_inputs, lean_interface["inputs"], label="next_inputs")
    return f"let i_next : Model.Inputs := {fields}; "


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


def _audit(uclean, model, request, directory, result, recheck, *, saved_record=None):
    submission_path = directory / "submission.json"
    record_path = directory / "audit-record.json"
    _write_json(submission_path, request)
    if saved_record is None:
        record = _require_success(uclean.audit_external_goal(model, submission_path))
    else:
        record = json.loads(Path(saved_record).read_text(encoding="utf-8"))
    expected = "PROVEN" if "proof" in request else "COUNTEREXAMPLE"
    bindings = record.get("bindings") if isinstance(record, dict) else None
    if (
        not isinstance(bindings, dict)
        or record.get("verdict") != expected
        or record.get("verifier") != "lean_kernel"
        or record.get("cache") is not False
        or record.get("search") is not False
        or bindings.get("submission") != request
    ):
        raise ValueError("unexpected uClean audit result")
    if saved_record is None:
        _write_json(record_path, record)
    if recheck:
        replay = _require_success(
            uclean.verify_audit_record(
                model, submission_path, saved_record or record_path
            )
        )
        if replay != record:
            raise ValueError("cold replay returned a different audit record")
    if saved_record is not None:
        _write_json(record_path, record)
    result.update(
        verdict="PROVED" if expected == "PROVEN" else expected,
        audit_record=record,
        rechecked=recheck,
        verifier=record["verifier"],
        verification_mode=record["verification_mode"],
        sampling=record["sampling"],
        witness=record["witness"],
        candidate_finder=record["candidate_finder"],
    )


def _package_model(package):
    package = getattr(package, "uclean_package", package)
    if hasattr(package, "model_path"):
        return Path(package.model_path), package.metadata
    package = Path(package)
    if not (package / "uclean-export.json").is_file():
        package = package / "uclean_package"
    metadata = json.loads((package / "uclean-export.json").read_text(encoding="utf-8"))
    return package / metadata["model"], metadata


def _lean_metadata(uclean, model, ir):
    word = _require_success(uclean.query_word_model(model))
    return word, _inspect(uclean, model, ir, word)


def _inspect(uclean, model, ir, word):
    internal_names = sorted(
        {
            node["name"]
            for node in ir["nodes"]
            if node["op"] == "signal"
            and word["signals"].get(node["name"], {}).get("kind") == "internal"
        }
    )
    return _require_success(uclean.inspect(model, compact=True, signals=internal_names))


def _run_audit(uclean, model, request, result, artifact_dir, *, saved_record=None):
    # U04 hashes the goal source. Bind the exact input IR and Picker export
    # identity even when different serializations compile to the same terms.
    request = dict(request)
    request["statement"] = (
        f"/- property sha256: {result['property_digest']}; "
        f"Picker build: {result['model_fingerprint']} -/ " + request["statement"]
    )
    result.update(
        submission=request,
        sampling=request["sampling"],
        candidate_finder=request.get("candidate_finder"),
    )
    try:
        if artifact_dir is None:
            with TemporaryDirectory(prefix="picker-lean-") as directory:
                _audit(
                    uclean,
                    model,
                    request,
                    Path(directory),
                    result,
                    True,
                    saved_record=saved_record,
                )
        else:
            directory = Path(mkdtemp(prefix="picker-lean-", dir=artifact_dir))
            result.update(
                submission_path=str(directory / "submission.json"),
                audit_record_path=str(directory / "audit-record.json"),
            )
            _audit(
                uclean,
                model,
                request,
                directory,
                result,
                True,
                saved_record=saved_record,
            )
    except (OSError, RuntimeError, ValueError) as error:
        _audit_failure(result, error)


def _audit_failure(result, error):
    result["reason"] = str(error)
    if isinstance(error, _AuditError):
        result["diagnostics"] = error.diagnostics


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


def _tuple(terms):
    terms = list(terms)
    return "(" + ", ".join(terms) + ")" if terms else "()"


class _InductionContract:
    """Compile the shared before-edge predicates and simultaneous ghost update."""

    def __init__(self, ir, word, inspected):
        if ir["default_sampling"] != "before_edge" or any(
            n["op"] == "signal" and n["phase"] != "before_edge" for n in ir["nodes"]
        ):
            raise ValueError("Lean induction requires before_edge observations")
        self.lean = inspected["lean"]
        reset = next((p for p in self.lean["inputs"] if p["name"] == "reset"), None)
        if reset is None or reset["width"] != 1:
            raise ValueError("induction requires a one-bit reset input")
        self.reset = f"i.{reset['lean_field']} = 1#1"
        self.ghosts = ir["ghost_state"]
        self.ghost_type = (
            " × ".join(f"BitVec {d['width']}" for d in self.ghosts) or "Unit"
        )
        projections = [
            "g" + ".2" * index + (".1" if index + 1 < len(self.ghosts) else "")
            for index in range(len(self.ghosts))
        ]
        self.projections = dict(zip((d["name"] for d in self.ghosts), projections))
        self.ghost_init = _tuple(
            f"{d['reset_value'] % (1 << d['width'])}#{d['width']}"
            if "reset_value" in d
            else projections[index].replace("g", "g0", 1)
            for index, d in enumerate(self.ghosts)
        )
        self.bodies = {}
        definitions = []
        for name, roots in (
            ("stepAssumptions", [c["root"] for c in ir["assumes"]]),
            ("invariants", [c["root"] for c in ir["invariants"]]),
            ("safety", [c["root"] for c in ir["assertions"]]),
            ("ghostStep", [ir["ghost_update"][d["name"]] for d in self.ghosts]),
        ):
            body, _, extra = _expressions(
                ir,
                word,
                self.lean,
                roots,
                inspected_words=inspected.get("signals", {}).get("words", {}),
                ghosts=self.projections,
                tuple_result=name == "ghostStep",
            )
            self.bodies[name] = body
            definitions.extend(extra)
        self.simp_definitions = ", ".join(
            dict.fromkeys(
                [
                    *self.bodies,
                    "ghostInit",
                    "Model.step_eq_shared",
                    "Model.stepShared",
                    "Model.State.regs",
                    "UCLean.bvMux",
                    *definitions,
                ]
            )
        )

    def inline(self, name, state, inputs, ghost):
        return f"((fun (s : Model.State) (i : Model.Inputs) (g : {self.ghost_type}) => {self.bodies[name]}) ({state}) ({inputs}) ({ghost}))"

    def statement(self, name):
        if name == "init":
            return f"∀ (g0 : {self.ghost_type}) (j : Model.Inputs), " + self.inline(
                "invariants", "next", "j", self.ghost_init
            )
        prefix = f"∀ (g : {self.ghost_type}), "
        assumes = self.inline("stepAssumptions", "s", "i", "g")
        invariant = self.inline("invariants", "s", "i", "g")
        if name == "preservation":
            updated = self.inline("ghostStep", "s", "i", "g")
            conclusion = "∀ (j : Model.Inputs), " + self.inline(
                "invariants", "next", "j", updated
            )
        else:
            conclusion = self.inline("safety", "s", "i", "g")
        return f"{prefix}{assumes} → {invariant} → {conclusion}"

    def _proof_header(self):
        source = (
            "import ExternalGoal\nimport Std.Tactic.BVDecide\nopen Model\n"
            f"\nprivate abbrev GhostTuple := {self.ghost_type}\n"
            f"private def ghostInit (g0 : GhostTuple) : GhostTuple := {self.ghost_init}\n"
        )
        for name, body in self.bodies.items():
            result = "GhostTuple" if name == "ghostStep" else "Prop"
            source += f"private def {name} (s : State) (i : Inputs) (g : GhostTuple) : {result} :=\n  {body}\n"
        return source

    def _lemma(self, name):
        types = {
            "init": f"{self.reset} → ∀ (g0 : GhostTuple) (j : Inputs), "
            "invariants (step s i).1 j (ghostInit g0)",
            "preservation": "∀ (g : GhostTuple), stepAssumptions s i g → invariants s i g → "
            "∀ (j : Inputs), invariants (step s i).1 j (ghostStep s i g)",
            "safety": "∀ (g : GhostTuple), stepAssumptions s i g → invariants s i g → safety s i g",
        }
        return (
            f"\nprivate theorem {name}_ok (s : State) (i : Inputs) : {types[name]} := by\n"
            f"  intro {'h g0 j' if name == 'init' else 'g ha hi' + (' j' if name == 'preservation' else '')}\n"
            f"  simp (config := {{ zetaDelta := true }}) [{self.simp_definitions}] at *\n"
            "  <;> bv_decide\n"
        )

    def obligation(self, name):
        return dict(
            initial_scope="all",
            sampling="before_edge",
            assumptions=self.reset if name == "init" else "True",
            statement=self.statement(name),
            proof=self._proof_header()
            + self._lemma(name)
            + (
                "\ntheorem submitted : ExternalTarget := by\n"
                "  intro s i h\n"
                f"  exact {name}_ok s i{' h' if name == 'init' else ''}\n"
            ),
        )

    def universal(self):
        step = self.inline("ghostStep", "acc.1", "u k", "acc.2")
        recursion = (
            f"Nat.rec (motive := fun _ => Model.State × ({self.ghost_type})) "
            f"(next, {self.ghost_init}) (fun k acc => ((Model.step acc.1 (u k)).1, {step}))"
        )
        assumes = self.inline("stepAssumptions", "(run k).1", "u k", "(run k).2")
        safety = self.inline("safety", "(run n).1", "u n", "(run n).2")
        statement = (
            f"∀ (u : Nat → Model.Inputs) (g0 : {self.ghost_type}), "
            f"let run := {recursion}; "
            f"∀ (n : Nat), (∀ k, k ≤ n → {assumes}) → {safety}"
        )
        proof = (
            self._proof_header()
            + "".join(self._lemma(name) for name in ("init", "preservation", "safety"))
            + """
theorem submitted : ExternalTarget := by
  intro s i hr _next _outputs u g0 _run n ha
  let run := Nat.rec (motive := fun _ => State × GhostTuple)
    ((step s i).1, ghostInit g0)
    (fun k acc => ((step acc.1 (u k)).1, ghostStep acc.1 (u k) acc.2))
  change ∀ k, k ≤ n → stepAssumptions (run k).1 (u k) (run k).2 at ha
  change safety (run n).1 (u n) (run n).2
  have inv : ∀ k, k ≤ n → invariants (run k).1 (u k) (run k).2 := by
    intro k
    induction k with
    | zero =>
      intro _
      exact init_ok s i hr g0 (u 0)
    | succ k ih =>
      intro hk
      have hprev := Nat.le_trans (Nat.le_succ k) hk
      exact preservation_ok (run k).1 (u k) (run k).2 (ha k hprev) (ih hprev) (u (k+1))
  exact safety_ok (run n).1 (u n) (run n).2 (ha n (Nat.le_refl n)) (inv n (Nat.le_refl n))
"""
        )
        return dict(
            initial_scope="all",
            sampling="before_edge",
            assumptions=self.reset,
            statement=statement,
            proof=proof,
        )


def _induction_result():
    return dict(
        verdict="UNKNOWN",
        reason=None,
        diagnostics=[],
        audit_record=None,
        rechecked=False,
        verifier=None,
        replay_eligible=False,
    )


def _bit_literal(value, width, *, signed=False):
    lower = -(1 << (width - 1)) if signed else 0
    upper = 1 << (width - int(signed))
    if type(value) is not int or not lower <= value < upper:
        raise ValueError(f"expected a {width}-bit value, got {value!r}")
    return f"{value % (1 << width)}#{width}"


def _ghost_literal(contract, snapshot):
    if not isinstance(snapshot, dict) or snapshot.keys() != contract.projections.keys():
        raise ValueError("candidate must supply each ghost field exactly once")
    return _tuple(
        _bit_literal(snapshot[d["name"]], d["width"], signed=d["signed"])
        for d in contract.ghosts
    )


_STEP_FIELDS = {"state", "inputs", "next_state", "outputs"}
_TRACE_FIELDS = _STEP_FIELDS | {
    "edge",
    "ghost_before",
    "ghost_after",
    "expected_deq_data",
    "actual_deq_data",
}


def _trace_observations(step, index, word, inspected):
    """Bind P06's optional phase observations as well as the replay fields."""
    if "observations" not in step:
        return []
    observations = step["observations"]
    if not isinstance(observations, dict) or not observations.keys() <= {
        "before_edge",
        "after_edge",
        "next_before_edge",
    }:
        raise ValueError("invalid candidate observations")
    lean = inspected["lean"]
    lookahead = _input_literal(step["observation_inputs"], lean["inputs"])
    ports = [
        {p["name"]: p["lean_field"] for p in lean[direction]}
        for direction in ("inputs", "outputs")
    ]
    conditions = []
    for phase, samples in sorted(observations.items()):
        if not isinstance(samples, dict):
            raise ValueError("candidate observations must be word maps")
        for name, value in sorted(samples.items()):
            signal = word["signals"][name]
            node = dict(
                name=name, phase=phase, width=signal["width"], signed=signal["signed"]
            )
            term, _, _ = _signal_term(
                node,
                word["signals"],
                *ports,
                False,
                inspected_words=inspected.get("signals", {}).get("words", {}),
            )
            literal = _bit_literal(value, signal["width"], signed=signal["signed"])
            conditions.append(f"({term} = {literal})")
    if conditions:
        bindings = f"let s := s{index}; let next := s{index + 1}; let i := i{index}; "
        bindings += f"let i_next := {lookahead}; "
        return ["(" + bindings + " ∧ ".join(conditions) + ")"]
    return []


def _trace_submission(contract, word, inspected, candidate, depth, finder):
    if not isinstance(candidate, dict) or candidate.keys() != {"edge", "trace"}:
        raise ValueError("candidate must supply edge and trace")
    trace = candidate["trace"]
    if (
        not isinstance(trace, list)
        or not 2 <= len(trace) <= depth + 1
        or type(candidate["edge"]) is not int
        or candidate["edge"] != len(trace)
    ):
        raise ValueError("candidate must end at a post-reset edge within depth")
    lean = contract.lean
    ports = lean["inputs"]
    output_types = {p["name"]: p["width"] for p in lean["outputs"]}
    state_width = word["state"]["width"]
    checks = []
    bindings = []
    for index, row in enumerate(trace):
        if (
            not isinstance(row, dict)
            or row.keys()
            not in (
                _TRACE_FIELDS,
                _TRACE_FIELDS | {"observations", "observation_inputs"},
            )
            or type(row["edge"]) is not int
            or row["edge"] != index + 1
        ):
            raise ValueError("invalid candidate trace step")
        incoming = _input_literal(row["inputs"], ports)
        start = _bit_literal(row["state"], state_width)
        end = _bit_literal(row["next_state"], state_width)
        if (
            not isinstance(row["outputs"], dict)
            or row["outputs"].keys() != output_types.keys()
        ):
            raise ValueError("outputs must supply each WordModel output port")
        for name, value in row["outputs"].items():
            _bit_literal(value, output_types[name])
        before = _ghost_literal(contract, row["ghost_before"])
        after = _ghost_literal(contract, row["ghost_after"])
        if index == 0:
            bindings.extend(
                [
                    f"let s0 := Model.initialState {start}; ",
                    f"let g0 : {contract.ghost_type} := {before}; ",
                ]
            )
        bindings.extend(
            [
                f"let i{index} := {incoming}; ",
                f"let s{index + 1} := (Model.step s{index} i{index}).1; ",
                f"let g{index + 1} : {contract.ghost_type} := "
                + contract.inline("ghostStep", f"s{index}", f"i{index}", f"g{index}")
                + "; ",
            ]
        )
        checks.extend(
            [
                f"s{index}.regs = {start}",
                f"s{index + 1}.regs = {end}",
                f"g{index} = {before}",
                f"g{index + 1} = {after}",
            ]
        )
        if "observation_inputs" in row and index + 1 < len(trace):
            if row["observation_inputs"] != trace[index + 1]["inputs"]:
                raise ValueError(
                    "candidate lookahead disagrees with the next edge inputs"
                )
        checks.extend(_trace_observations(row, index, word, inspected))
        if index == 0:
            checks += [
                "(let i := i0; " + contract.reset + ")",
                f"g1 = {contract.ghost_init}",
            ]
        else:
            checks += [
                contract.inline(
                    "stepAssumptions", f"s{index}", f"i{index}", f"g{index}"
                )
            ]
            # Invariants may fail before an observable failure; only check safety here.
            if index + 1 < len(trace):
                checks += [
                    contract.inline("safety", f"s{index}", f"i{index}", f"g{index}")
                ]
        checks.extend(_trace_dequeue(contract, row, index, output_types))

    last = len(trace) - 1
    safety = contract.inline("safety", f"s{last}", f"i{last}", f"g{last}")
    # U04 proves the negation of the final statement. A false Boolean here
    # would mean the prefix was invalid or the final edge still satisfied safety.
    prefix = " && ".join(f"decide ({check})" for check in checks)
    statement = "".join(bindings) + f"({prefix} && !decide {safety}) = false"
    return dict(
        initial_scope="init",
        sampling="after_edge",
        assumptions="True",
        statement=statement,
        candidate_finder=finder,
        witness=[{key: row[key] for key in sorted(_STEP_FIELDS)} for row in trace],
    )


def _trace_dequeue(contract, row, index, ports):
    def check(value, condition, actual):
        if value is None:
            return f"¬ ({condition})"
        return f"({condition} ∧ {actual} = {_bit_literal(value, ports['deq_data'])})"

    expected, actual = row["expected_deq_data"], row["actual_deq_data"]
    if index == 0:
        if expected is not None or actual is not None:
            raise ValueError("the reset edge has no dequeue observation")
        return []
    count = contract.projections["ref_count"].replace("g", f"g{index}", 1)
    head = contract.projections["ref_slot0"].replace("g", f"g{index}", 1)
    fields = {p["name"]: p["lean_field"] for p in contract.lean["outputs"]}
    out = f"(Model.step s{index} i{index}).2.outputs"
    return [
        check(expected, f"{count} ≠ 0", head),
        check(
            actual, f"{out}.{fields['deq_valid']} = 1#1", f"{out}.{fields['deq_data']}"
        ),
    ]


def _audit_candidate(
    uclean,
    model,
    contract,
    word,
    inspected,
    candidate,
    finder,
    result,
    artifact_dir,
    saved_record,
):
    try:
        candidate = deepcopy(candidate)
        request = _trace_submission(
            contract, word, inspected, candidate, result["depth"], finder
        )
        candidate_json = json.dumps(candidate, sort_keys=True, allow_nan=False)
        digest = hashlib.sha256(candidate_json.encode()).hexdigest()
        # Bind even fields that are free in the model (e.g. unused lookahead) to the receipt.
        request["statement"] = (
            f"/- candidate sha256: {digest} -/ " + request["statement"]
        )
    except (ValueError, TypeError, KeyError) as error:
        _audit_failure(result, error)
        return
    _run_audit(uclean, model, request, result, artifact_dir, saved_record=saved_record)
    if result["verdict"] == "COUNTEREXAMPLE":
        result.update(
            initial_scope="init",
            counterexample=candidate,
            replay_eligible=True,
            reachability_scope="reset_reachable_trace",
            checked_post_reset_depth=candidate["edge"] - 1,
            reason=None,
        )


def _audit_obligation_candidate(
    uclean,
    model,
    contract,
    word,
    inspected,
    name,
    candidate,
    finder,
    evidence,
    artifact_dir,
):
    try:
        candidate = deepcopy(candidate)
        if not isinstance(candidate, dict) or candidate.keys() != _STEP_FIELDS | {
            "ghost_before",
            "ghost_after",
            "observations",
            "observation_inputs",
        }:
            raise ValueError("expected a P06 obligation countermodel")
        ports = contract.lean["inputs"]
        lookahead = _input_literal(candidate["observation_inputs"], ports)
        before = _ghost_literal(contract, candidate["ghost_before"])
        after = _ghost_literal(contract, candidate["ghost_after"])
        bindings = (
            f"let s0 := s; let i0 := i; let s1 := next; "
            f"let g0 : {contract.ghost_type} := {before}; "
        )
        checks = _trace_observations(candidate, 0, word, inspected)
        if name == "init":
            checks += [
                contract.reset,
                f"{contract.ghost_init} = {after}",
            ]
            conclusion = contract.inline("invariants", "s1", lookahead, after)
        else:
            checks.extend(
                [
                    contract.inline("stepAssumptions", "s0", "i0", "g0"),
                    contract.inline("invariants", "s0", "i0", "g0"),
                    contract.inline("ghostStep", "s0", "i0", "g0") + f" = {after}",
                ]
            )
            conclusion = (
                contract.inline("invariants", "s1", lookahead, after)
                if name == "preservation"
                else contract.inline("safety", "s0", "i0", "g0")
            )
        prefix = " && ".join(
            f"decide ({check})" for check in [*checks, f"¬ {conclusion}"]
        )
        request = dict(
            initial_scope="init" if name == "init" else "all",
            sampling="after_edge",
            assumptions="True",
            statement=bindings + f"({prefix}) = false",
            candidate_finder=finder,
            witness=[{key: candidate[key] for key in sorted(_STEP_FIELDS)}],
        )
    except (ValueError, KeyError, TypeError) as error:
        _audit_failure(evidence, error)
        return
    _run_audit(uclean, model, request, evidence, artifact_dir)
    if evidence["verdict"] == "COUNTEREXAMPLE":
        evidence.update(verdict="CTI", witness=candidate, reason=None)


def _smt_inventory(word, inspected, names):
    signals = word["signals"]
    state = {}
    for name in names:
        signal = signals[name]
        if signal["kind"] == "internal":
            alias = inspected["signals"]["words"][name].get("driver", {}).get("op", {})
            signal = signals.get(alias.get("ref"), signal)
        if signal["kind"] in ("register", "memory"):
            state[name] = signal
    inputs = {
        name: s
        for name, s in signals.items()
        if s["kind"] == "input" and s["smt"]["field"] is not None
    }
    outputs = {name: s for name, s in signals.items() if s["kind"] == "output"}
    return state, inputs, outputs


def _smt_packed(z3, fields, values, width):
    layout = sorted((s["smt"]["field"]["lsb"], name) for name, s in fields.items())
    size = 0
    words = []
    for lsb, name in layout:
        if lsb != size:
            raise ValueError(
                "word correspondence must cover each packed bit exactly once"
            )
        words.append(values[name])
        size += values[name].size()
    if size != width:
        raise ValueError("word correspondence does not cover the packed layout")
    return words[0] if len(words) == 1 else z3.Concat(*reversed(words))


def _smt_relations(z3, word, inventory, current, following, incoming):
    state, inputs, outputs = inventory
    state_width, input_width = word["state"]["width"], word["inputs"]["width"]
    bindings = {
        name: z3.FreshConst(z3.BitVecSort(width))
        for name, width in (("s", state_width), ("q", state_width), ("i", input_width))
    }
    substitutions = [
        (bindings["s"], _smt_packed(z3, state, current, state_width)),
        (bindings["q"], _smt_packed(z3, state, following, state_width)),
        (bindings["i"], _smt_packed(z3, inputs, incoming, input_width)),
    ]
    checks = [word["smt2"], "(assert (init s))", "(assert (trans s i q))"]
    for index, (name, signal) in enumerate(sorted(outputs.items())):
        key = f"out{index}"
        bindings[key] = z3.FreshConst(z3.BitVecSort(signal["width"]))
        observation = word["signals"][name]["smt"]["observation"]
        checks.append(f"(assert (= {key} ({observation} s i)))")
    parsed = list(z3.parse_smt2_string("\n".join(checks), decls=bindings))
    expressions = [*parsed[:2], *(e.arg(1) for e in parsed[2:])]
    return [z3.substitute(expr, *substitutions) for expr in expressions]


def _frontend_equivalence(uclean, ir, primary, peer):
    """Compare arbitrary related pre/post states and named ports in U03 QF_BV."""
    import z3

    models = {}
    evidence = dict(
        verdict="UNKNOWN",
        step_agreement=False,
        models=models,
        method="word_smt_z3",
        reason=None,
    )
    try:
        names = sorted(ir["signals"])
        inventories = []
        exports = []
        for model, metadata, word, inspected in (primary, peer):
            inventory = _smt_inventory(word, inspected, names)
            exported = _require_success(
                uclean.export_word_smt(model, target_signals=sorted(inventory[2]))
            )
            frontend = exported["frontend"]
            if frontend != word["frontend"] or exported["top"] != metadata["top"]:
                raise ValueError("WordModel identity disagrees with Picker metadata")
            models[frontend] = dict(
                top=exported["top"],
                model_fingerprint=metadata["build_fingerprint"],
                source_sha256=metadata["snapshot"]["sha256"],
                word_smt_sha256=hashlib.sha256(exported["smt2"].encode()).hexdigest(),
            )
            inventories.append(inventory)
            exports.append(exported)
        if (
            set(models) != {"native_firrtl", "native_rtlil"}
            or exports[0]["top"] != exports[1]["top"]
        ):
            raise ValueError(
                "expected paired native FIRRTL and RTLIL models of the same top"
            )

        def types(inventory):
            return [
                {name: property_ir.value_type(s) for name, s in group.items()}
                for group in inventory
            ]

        if types(inventories[0]) != types(inventories[1]):
            raise ValueError(
                "named state, input or output types differ across frontends"
            )

        def fresh(fields):
            return {
                name: z3.FreshConst(z3.BitVecSort(s["width"]))
                for name, s in fields.items()
            }

        state, inputs, _ = inventories[0]
        current, following, incoming = fresh(state), fresh(state), fresh(inputs)
        left, right = [
            _smt_relations(z3, word, inventory, current, following, incoming)
            for word, inventory in zip(exports, inventories)
        ]
        solver = z3.Solver()
        status = solver.check(z3.Or(*(a != b for a, b in zip(left, right))))
        if status == z3.unsat:
            evidence.update(verdict="PROVED", step_agreement=True)
        else:
            evidence["reason"] = (
                "native WordModels disagree"
                if status == z3.sat
                else solver.reason_unknown()
            )
    except (OSError, RuntimeError, ValueError, KeyError, z3.Z3Exception) as error:
        evidence["reason"] = str(error)
    return evidence


def _induction_context(uclean, package, prop, depth):
    if type(depth) is not int or depth < 0:
        raise ValueError("expected nonnegative post-reset depth")
    if isinstance(prop, str):
        serialized, ir = prop, property_ir.from_json(prop)
    else:
        serialized, ir = property_ir.to_json(prop), prop
    model, metadata = _package_model(package)
    fingerprint = metadata["build_fingerprint"]
    if (
        not isinstance(fingerprint, str)
        or len(fingerprint) != 64
        or any(char not in "0123456789abcdef" for char in fingerprint)
    ):
        raise ValueError("expected a Picker SHA-256 build fingerprint")
    word, inspected = _lean_metadata(uclean, model, ir)
    contract = _InductionContract(ir, word, inspected)
    result = _induction_result()
    result.update(
        engine="lean",
        depth=depth,
        checked_post_reset_depth=0,
        default_sampling=ir["default_sampling"],
        initial_scope="all",
        reset_cycles=1,
        model_fingerprint=fingerprint,
        property_digest=hashlib.sha256(serialized.encode()).hexdigest(),
        obligations={},
        counterexample=None,
        reachability=None,
        reachability_scope="post_reset_arbitrary_cycle",
        frontend=word["frontend"],
        frontend_equivalence=None,
    )
    return ir, model, metadata, word, inspected, contract, result


def verify_induction_candidate(
    package,
    prop,
    candidate,
    *,
    depth,
    candidate_finder="external",
    artifact_dir=None,
    saved_audit_record=None,
):
    """Kernel-check a P06 counterexample without rerunning induction.

    The candidate has ``edge`` and ``trace`` keys; its outputs are sampled
    after the edge as in P06. With a saved receipt, reconstruct the submission
    from the supplied evidence and verify it against that receipt cold.
    """
    import uclean

    _, model, _, word, inspected, contract, result = _induction_context(
        uclean, package, prop, depth
    )
    _audit_candidate(
        uclean,
        model,
        contract,
        word,
        inspected,
        candidate,
        candidate_finder,
        result,
        artifact_dir,
        saved_audit_record,
    )
    return result


def prove_induction(
    package,
    prop,
    *,
    depth=1,
    artifact_dir=None,
    equivalent_package=None,
    candidate=None,
    candidate_finder="external",
    saved_audit_record=None,
    obligation_candidates=None,
):
    """Cold-audit the three obligations and unbounded post-reset safety theorem.

    ``prop`` is a Property IR v1 dict or serialized JSON. ``depth`` bounds
    supplied counterexample evidence, excluding the reset edge. Without a
    candidate this engine attempts only induction. An ``equivalent_package``
    requests an independent U03 step comparison with the other native frontend.
    ``artifact_dir`` retains the U04 submissions and receipts for cold replay.
    ``obligation_candidates`` maps obligation names to P06 witnesses; only
    kernel-checked countermodels are reported as non-replayable CTIs.
    """
    import uclean

    ir, model, metadata, word, inspected, contract, result = _induction_context(
        uclean, package, prop, depth
    )
    for name in ("init", "preservation", "safety"):
        obligation = result["obligations"][name] = _induction_result()
        obligation.update(
            initial_scope="all",
            property_digest=result["property_digest"],
            model_fingerprint=result["model_fingerprint"],
        )
        _run_audit(uclean, model, contract.obligation(name), obligation, artifact_dir)
        if obligation["verdict"] == "UNKNOWN" and name in (obligation_candidates or {}):
            _audit_obligation_candidate(
                uclean,
                model,
                contract,
                word,
                inspected,
                name,
                obligation_candidates[name],
                candidate_finder,
                obligation,
                artifact_dir,
            )
    failed = [
        name
        for name, row in result["obligations"].items()
        if row["verdict"] != "PROVED"
    ]
    if failed:
        result["reason"] = "unaudited obligations: " + ", ".join(failed)
        result["reachability"] = dict(
            verdict="UNKNOWN",
            post_reset_depth_limit=depth,
            reason="no reset-reachable candidate supplied",
        )
    else:
        _run_audit(uclean, model, contract.universal(), result, artifact_dir)
    if candidate is not None and result["verdict"] == "UNKNOWN":
        _audit_candidate(
            uclean,
            model,
            contract,
            word,
            inspected,
            candidate,
            candidate_finder,
            result,
            artifact_dir,
            saved_audit_record,
        )
        result["reachability"] = dict(
            verdict=result["verdict"],
            post_reset_depth_limit=depth,
            reason=result["reason"],
        )
    if equivalent_package is not None:
        peer_model, peer_metadata = _package_model(equivalent_package)
        peer_word, peer_inspected = _lean_metadata(uclean, peer_model, ir)
        evidence = _frontend_equivalence(
            uclean,
            ir,
            (model, metadata, word, inspected),
            (peer_model, peer_metadata, peer_word, peer_inspected),
        )
        result["frontend_equivalence"] = evidence
        if result["audit_record"] and word["frontend"] in evidence["models"]:
            evidence["models"][word["frontend"]]["model_sha256"] = result[
                "audit_record"
            ]["bindings"]["model_sha256"]
    return result
