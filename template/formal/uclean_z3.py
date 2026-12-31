"""Check external Python properties against a property-free uClean export."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import uclean
import z3

from . import property_ir as ir


def _success(report):
    if report["outcome"] != "success":
        raise ValueError(report["diagnostics"])
    return report


def _evaluate(node, args, samples, ghost, nodes):
    op = node["op"]
    if op == "ghost":
        return ghost[node["name"]]
    # Comparisons always return an unsigned predicate; use the operand type.
    if op in ("lt", "le", "gt", "ge") and not nodes[node["args"][0]]["signed"]:
        compare = {"lt": z3.ULT, "le": z3.ULE, "gt": z3.UGT, "ge": z3.UGE}[op]
        return z3.If(compare(*args), z3.BitVecVal(1, 1), z3.BitVecVal(0, 1))
    if op == "wrap":
        return z3.Extract(node["width"] - 1, 0, args[0])
    if op == "shr":
        return z3.LShR(*args)
    if op == "signal":
        return samples[node["phase"], node["name"]]
    if op == "const":
        return z3.BitVecVal(node["value"], node["width"])
    if op == "not":
        return ~args[0]
    if op == "mux":
        return z3.If(args[0] == 1, args[1], args[2])
    value = ir.OPS[op][1](*args)
    return (
        z3.If(value, z3.BitVecVal(1, 1), z3.BitVecVal(0, 1))
        if z3.is_bool(value)
        else value
    )


def _ports(packed, word):
    ports = {}
    for name, signal in word["signals"].items():
        field = signal["smt"]["field"]
        if signal["kind"] == "input" and field:
            ports[name] = (packed >> field["lsb"]) & ((1 << signal["width"]) - 1)
    return ports


def _complete_outputs(path, word, trace, packed_inputs):
    # U04 needs all ports, even when the property only reads internal state.
    # Decode missing ports on fixed concrete steps, outside the proof cone.
    missing = sorted(
        name
        for name, s in word["signals"].items()
        if s["kind"] == "output" and name not in trace[0]["outputs"]
    )
    if not missing:
        return
    ports = word
    if any(not word["signals"][name]["smt"]["observation"] for name in missing):
        ports = _success(uclean.export_word_smt(path, target_signals=missing))
    script = [ports["smt2"]]
    for frame, packed in zip(trace, packed_inputs):
        state = f"(_ bv{frame['next_state']} {word['state']['width']})"
        inputs = f"(_ bv{packed} {word['inputs']['width']})"
        for name in missing:
            symbol = ports["signals"][name]["smt"]["observation"]
            width = ports["signals"][name]["width"]
            script.append(f"(assert (= ({symbol} {state} {inputs}) (_ bv0 {width})))")
    equations = iter(z3.parse_smt2_string("\n".join(script)))
    for frame in trace:
        for name in missing:
            frame["outputs"][name] = z3.simplify(next(equations).arg(0)).as_long()


def _trace(model, frames, word, lookahead, path):
    def concrete(value):
        return model.eval(value, model_completion=True).as_long()

    trace = []
    history = []
    for current, incoming, following, observations in frames:
        phases = {}
        for (phase, name), value in observations.items():
            phases.setdefault(phase, {})[name] = concrete(value)
        history.append(phases)
        outputs = {
            name: concrete(value)
            for (phase, name), value in observations.items()
            if phase == "after_edge" and word["signals"][name]["kind"] == "output"
        }
        trace.append(
            dict(
                state=concrete(current),
                inputs=_ports(concrete(incoming), word),
                next_state=concrete(following),
                outputs=outputs,
            )
        )
    witness = dict(
        trace=trace,
        observations=history,
        packed_inputs=[concrete(f[1]) for f in frames],
    )
    if "next_before_edge" in history[-1]:
        witness["observation_inputs"] = _ports(concrete(lookahead), word)
    _complete_outputs(path, word, trace, witness["packed_inputs"])
    return witness


def _bind(prop, types, default_sampling):
    spec = (
        prop
        if isinstance(prop, dict)
        else ir.compile_property(prop, types, default_sampling=default_sampling)
    )
    order = ir.validate_property_ir(spec)
    nodes = spec["nodes"]
    roots = [check["root"] for group in ir.GROUPS for check in spec[group]]
    active = _root_nodes(nodes, order, [*roots, *spec["ghost_update"].values()])
    reads = set()
    for index in active:
        n = nodes[index]
        if n["op"] == "signal":
            name = n["name"]
            if types.get(name) != spec["signals"][name]:
                raise ValueError(f"signal type mismatch: {name}")
            reads.add((n["phase"], name))
    return spec, active, reads


def _package_model(package):
    package = getattr(package, "uclean_package", package)
    if hasattr(package, "model_path"):
        return package.model_path, package.metadata
    root = Path(package)
    if not (root / "uclean-export.json").exists():
        root = root / "uclean_package"
    metadata = json.loads((root / "uclean-export.json").read_text())
    return root / metadata["model"], metadata


def _signal_types(inventory):
    return {
        name: dict(width=s["width"], signed=s["signed"])
        for name, s in inventory.items()
    }


def verify(
    package,
    prop,
    *,
    engine="z3",
    mode="step",
    depth=1,
    timeout_ms=None,
    initial_scope="all",
    reset_cycles=0,
    full_export=False,
    default_sampling="before_edge",
):
    """Return per-target results for a Python function or validated Property IR.

    ``step`` quantifies over one transition in the declared scope. ``bmc``
    checks successive prefixes, stopping each target at its first witness or
    unknown. Depth excludes the synchronous active-high reset prefix. Trace
    outputs use after_edge; observations retain each requested phase separately.
    """
    if engine != "z3":
        raise ValueError('expected engine="z3"')
    if (
        mode not in ("step", "bmc")
        or type(depth) is not int
        or type(reset_cycles) is not int
        or depth < 1
        or (mode == "step" and depth != 1)
        or reset_cycles < 0
    ):
        raise ValueError(
            "expected one step or positive BMC depth and nonnegative reset_cycles"
        )
    path, metadata = _package_model(package)
    inventory = _success(uclean.query_word_model(path))["signals"]
    types = _signal_types(inventory)
    spec, active, reads = _bind(prop, types, default_sampling)
    if reset_cycles:
        if (
            types.get("reset") != dict(width=1, signed=False)
            or inventory["reset"]["kind"] != "input"
        ):
            raise ValueError("reset_cycles requires a one-bit reset input")
        reads.add(("before_edge", "reset"))
    for phase, name in reads:
        if phase not in inventory[name]["read_phases"]:
            raise ValueError(f"cannot read {name} at {phase}")
    names = sorted({name for _, name in reads})
    word = _success(
        uclean.export_word_smt(path, target_signals=None if full_export else names)
    )
    reads.update(
        ("after_edge", name) for name in names if inventory[name]["kind"] == "output"
    )
    state = z3.BitVec("s", word["state"]["width"])
    inputs = z3.BitVec("i", word["inputs"]["width"])
    post = z3.BitVec("post", state.size())
    future = z3.BitVec("future", inputs.size())
    bindings = {"s": state, "i": inputs, "post": post, "future": future}
    script = [word["smt2"], "(assert (trans s i post))"]
    samples = {}
    for phase, name in sorted(reads):
        signal = word["signals"][name]
        symbol = signal["smt"]["observation"]
        key = f"v{len(samples)}"
        bindings[key] = samples[phase, name] = z3.BitVec(key, signal["width"])
        source = "s" if phase == "before_edge" else "post"
        port = "future" if phase == "next_before_edge" else "i"
        script.append(f"(assert (= {key} ({symbol} {source} {port})))")
    if timeout_ms is not None and (type(timeout_ms) is not int or timeout_ms < 0):
        raise ValueError("expected nonnegative timeout_ms")
    solver = _solver(timeout_ms)
    if initial_scope == "init":
        solver.add(
            z3.parse_smt2_string(word["smt2"] + "(assert (init s))", decls=bindings)
        )
    elif initial_scope != "all":
        raise ValueError("unknown initial_scope")
    equations = z3.parse_smt2_string("\n".join(script), decls=bindings)
    summary = dict(
        engine=engine,
        timeout_ms=timeout_ms,
        mode=mode,
        depth=depth,
        reset_cycles=reset_cycles,
        model_fingerprint=metadata["build_fingerprint"],
        property_digest=hashlib.sha256(ir.to_json(spec).encode()).hexdigest(),
        exported_scope=word["exported_scope"],
        initial_scope=initial_scope,
        target_signals=names,
        default_sampling=spec["default_sampling"],
    )
    targets = []
    checks = []
    for group, kind in [
        ("assertions", "assert"),
        ("covers", "cover"),
        ("invariants", "invariant"),
        ("obligations", "obligation"),
    ]:
        for index, check in enumerate(spec[group]):
            checks.append(check)
            kind = check.get("kind", kind)
            verdict = (
                "UNREACHED"
                if kind in ("cover", "reachability")
                else ("PROVED" if mode == "step" else "BOUNDED")
            )
            targets.append(
                dict(
                    **summary,
                    name=f"{kind}_{index}",
                    kind=kind,
                    verdict=verdict,
                    checked_depth=0,
                    reason=None,
                    trace=[],
                )
            )
    frames = []
    ghost = _reset_ghost(spec, _ghost_snapshot(spec))
    lookahead = z3.FreshConst(inputs.sort())
    for cycle in range(reset_cycles + depth):
        current = frames[-1][2] if frames else state
        incoming = lookahead
        lookahead = z3.FreshConst(inputs.sort())
        following = z3.FreshConst(post.sort())
        observations = {k: z3.FreshConst(v.sort()) for k, v in samples.items()}
        subst = [
            (state, current),
            (inputs, incoming),
            (post, following),
            (future, lookahead),
        ]
        subst.extend((v, observations[k]) for k, v in samples.items())
        solver.add([z3.substitute(eq, *subst) for eq in equations])
        frames.append((current, incoming, following, observations))
        if cycle < reset_cycles:
            solver.add(observations["before_edge", "reset"] == 1)
            continue
        values = _property_values(spec, active, observations, ghost)
        for assume in spec["assumes"]:
            solver.add(values[assume["root"]] == 1)
        ghost = _ghost_update(spec, values)
        for target, check in zip(targets, checks):
            if target["kind"] == "init" and cycle > reset_cycles:
                continue
            if target["trace"] or target["verdict"] == "UNKNOWN":
                continue
            target["checked_depth"] = cycle - reset_cycles + 1
            target["checked_cycles"] = [reset_cycles, cycle]
            cover = target["kind"] in ("cover", "reachability")
            status = solver.check(values[check["root"]] == int(cover))
            if status == z3.sat:
                target.update(
                    verdict="COVERED" if cover else "COUNTEREXAMPLE",
                    **_trace(solver.model(), frames, word, lookahead, path),
                )
            elif status == z3.unknown:
                target.update(verdict="UNKNOWN", reason=solver.reason_unknown())
    return dict(**summary, targets=targets)


class _InductionModel:
    """Instantiate the exported transition and observation functions on a step."""

    def __init__(self, path, reads):
        self.word = _success(
            uclean.export_word_smt(
                path, target_signals=sorted({name for _, name in reads})
            )
        )
        self.state_sort = z3.BitVecSort(self.word["state"]["width"])
        self.input_sort = z3.BitVecSort(self.word["inputs"]["width"])
        self.parameters = {
            name: z3.FreshConst(sort)
            for name, sort in (
                ("s", self.state_sort),
                ("i", self.input_sort),
                ("post", self.state_sort),
                ("future", self.input_sort),
            )
        }
        bindings = self.parameters.copy()
        script = [self.word["smt2"], "(assert (init s))", "(assert (trans s i post))"]
        self.reads = sorted(reads)
        for index, (phase, name) in enumerate(self.reads):
            signal = self.word["signals"][name]
            source = "s" if phase == "before_edge" else "post"
            port = "future" if phase == "next_before_edge" else "i"
            key = f"v{index}"
            bindings[key] = z3.FreshConst(z3.BitVecSort(signal["width"]))
            script.append(
                f"(assert (= {key} ({signal['smt']['observation']} {source} {port})))"
            )
        equations = z3.parse_smt2_string("\n".join(script), decls=bindings)
        self.initial, self.transition = equations[0], equations[1]
        self.observations = [equation.arg(1) for equation in list(equations)[2:]]

    def init(self, state):
        return z3.substitute(self.initial, (self.parameters["s"], state))

    def step(self, state, inputs, next_state, next_inputs):
        substitutions = list(
            zip(self.parameters.values(), (state, inputs, next_state, next_inputs))
        )
        return (
            z3.substitute(self.transition, *substitutions),
            {
                key: z3.substitute(term, *substitutions)
                for key, term in zip(self.reads, self.observations)
            },
        )


def _root_nodes(nodes, order, roots):
    live = set(roots)
    for index in reversed(order):
        if index in live:
            live.update(nodes[index]["args"])
    return [index for index in order if index in live]


def _property_values(spec, active, samples, ghost):
    nodes = spec["nodes"]
    values = {}
    for index in active:
        node = nodes[index]
        values[index] = _evaluate(
            node, [values[j] for j in node["args"]], samples, ghost, nodes
        )
    return values


def _ghost_snapshot(spec):
    return {
        decl["name"]: z3.FreshConst(z3.BitVecSort(decl["width"]), "ghost")
        for decl in spec["ghost_state"]
    }


def _reset_ghost(spec, prior):
    return {
        decl["name"]: z3.BitVecVal(decl["reset_value"], decl["width"])
        if "reset_value" in decl
        else prior[decl["name"]]
        for decl in spec["ghost_state"]
    }


def _check_all(spec, group, values):
    return z3.And(*(values[check["root"]] == 1 for check in spec[group]))


def _ghost_update(spec, values):
    return {name: values[root] for name, root in spec["ghost_update"].items()}


def _post_invariant_values(spec, active, samples, ghost):
    following = {
        ("before_edge", name): value
        for (phase, name), value in samples.items()
        if phase == "next_before_edge"
    }
    return _property_values(spec, active, following, ghost)


def _solver(timeout_ms):
    solver = z3.Solver()
    if timeout_ms is not None:
        solver.set(timeout=timeout_ms)
    return solver


@dataclass
class _InductionStep:
    state: z3.BitVecRef
    incoming: z3.BitVecRef
    following: z3.BitVecRef
    lookahead: z3.BitVecRef
    samples: dict
    ghost: dict
    next_ghost: dict


def _decode_samples(word, samples, evaluate):
    observations = {}
    for (phase, name), expr in samples.items():
        value = evaluate(expr)
        observations.setdefault(phase, {})[name] = (
            value.as_signed_long()
            if word["signals"][name]["signed"]
            else value.as_long()
        )
    return observations, {
        name: evaluate(samples["after_edge", name]).as_long()
        for name, signal in word["signals"].items()
        if signal["kind"] == "output"
    }


def _concrete_step(model, word, spec, step):
    def evaluate(term):
        return model.eval(term, model_completion=True)

    def ghosts(snapshot):
        result = {}
        for decl in spec["ghost_state"]:
            name = decl["name"]
            value = evaluate(snapshot[name])
            result[name] = value.as_signed_long() if decl["signed"] else value.as_long()
        return result

    observations, outputs = _decode_samples(word, step.samples, evaluate)
    return dict(
        state=evaluate(step.state).as_long(),
        inputs=_ports(evaluate(step.incoming).as_long(), word),
        next_state=evaluate(step.following).as_long(),
        outputs=outputs,
        observations=observations,
        observation_inputs=_ports(evaluate(step.lookahead).as_long(), word),
        ghost_before=ghosts(step.ghost),
        ghost_after=ghosts(step.next_ghost),
    )


def _reachable_property(spec, order):
    # Keep only the runtime judgments and their dependency cone. The public
    # concrete evaluator visits every node, including disconnected ones.
    groups = {
        group: spec[group] if group in ("assumes", "assertions") else []
        for group in ir.GROUPS
    }
    roots = [c["root"] for checks in groups.values() for c in checks]
    active = _root_nodes(spec["nodes"], order, [*roots, *spec["ghost_update"].values()])
    index = {old: new for new, old in enumerate(active)}
    nodes = [
        dict(
            spec["nodes"][old], args=[index[arg] for arg in spec["nodes"][old]["args"]]
        )
        for old in active
    ]
    return dict(
        spec,
        nodes=nodes,
        ghost_update={name: index[root] for name, root in spec["ghost_update"].items()},
        **{
            group: [dict(c, root=index[c["root"]]) for c in checks]
            for group, checks in groups.items()
        },
    )


def _pack_inputs(word, inputs):
    return sum(
        value << word["signals"][name]["smt"]["field"]["lsb"]
        for name, value in inputs.items()
    )


def _verify_reachable_trace(model, spec, trace):
    """Re-evaluate fixed transitions and the concrete IR, including earlier edges."""
    for index, step in enumerate(trace):
        state = z3.BitVecVal(step["state"], model.state_sort)
        following = z3.BitVecVal(step["next_state"], model.state_sort)
        incoming = z3.BitVecVal(
            _pack_inputs(model.word, step["inputs"]), model.input_sort
        )
        lookahead = z3.BitVecVal(
            _pack_inputs(model.word, step["observation_inputs"]), model.input_sort
        )
        transition, samples = model.step(state, incoming, following, lookahead)
        if not z3.is_true(z3.simplify(transition)):
            return False
        observations, outputs = _decode_samples(model.word, samples, z3.simplify)
        if observations != step["observations"] or outputs != step["outputs"]:
            return False
        if index == 0:
            reset_ghost = {
                decl["name"]: decl.get(
                    "reset_value", step["ghost_before"][decl["name"]]
                )
                for decl in spec["ghost_state"]
            }
            if (
                step["inputs"]["reset"] != 1
                or step["ghost_after"] != reset_ghost
                or not z3.is_true(z3.simplify(model.init(state)))
            ):
                return False
            continue
        previous = trace[index - 1]
        if (
            previous["next_state"] != step["state"]
            or previous["ghost_after"] != step["ghost_before"]
            or previous["observation_inputs"] != step["inputs"]
        ):
            return False
        result = ir.evaluate_property_ir(spec, observations, step["ghost_before"])
        if (
            not all(result["assumes"])
            or result["ghost_update"] != step["ghost_after"]
            or result["passed"] != (index < len(trace) - 1)
        ):
            return False
    return True


def _stimulus_constraints(word, stimulus_prefix):
    constraints = []
    for edge, row in enumerate(stimulus_prefix, start=1):
        if not isinstance(row, dict):
            raise ValueError(f"stimulus edge {edge}: expected an input map")
        fields = []
        for name, value in row.items():
            signal = word["signals"].get(name, {})
            if signal.get("kind") != "input" or not signal["smt"]["field"]:
                raise ValueError(f"stimulus edge {edge}: unknown input {name}")
            width = signal["width"]
            if type(value) is not int or not 0 <= value < 1 << width:
                raise ValueError(f"stimulus edge {edge}: {name} must fit {width} bits")
            lsb = signal["smt"]["field"]["lsb"]
            fields.append((lsb, width, value))
        if edge == 1 and row.get("reset", 1) != 1:
            raise ValueError("stimulus edge 1 must assert reset")
        constraints.append(fields)
    return constraints


def _drive(solver, packed, stimulus, index):
    if index < len(stimulus):
        solver.add(
            *(
                z3.Extract(lsb + width - 1, lsb, packed) == value
                for lsb, width, value in stimulus[index]
            )
        )


def _reachability(model, spec, active, depth, timeout_ms, stimulus):
    spec = _reachable_property(spec, active)
    active = ir.validate_property_ir(spec)
    solver = _solver(timeout_ms)
    state, post_reset = (z3.FreshConst(model.state_sort) for _ in range(2))
    reset_inputs, incoming = (z3.FreshConst(model.input_sort) for _ in range(2))
    transition, samples = model.step(state, reset_inputs, post_reset, incoming)
    solver.add(model.init(state), transition, samples["before_edge", "reset"] == 1)
    _drive(solver, reset_inputs, stimulus, 0)
    _drive(solver, incoming, stimulus, 1)
    pre_reset_ghost = _ghost_snapshot(spec)
    ghost = _reset_ghost(spec, pre_reset_ghost)
    frames = [
        _InductionStep(
            state, reset_inputs, post_reset, incoming, samples, pre_reset_ghost, ghost
        )
    ]
    state = post_reset
    for cycle in range(1, depth + 1):
        following = z3.FreshConst(model.state_sort)
        lookahead = z3.FreshConst(model.input_sort)
        _drive(solver, lookahead, stimulus, cycle + 1)
        transition, samples = model.step(state, incoming, following, lookahead)
        values = _property_values(spec, active, samples, ghost)
        next_ghost = _ghost_update(spec, values)
        frames.append(
            _InductionStep(
                state, incoming, following, lookahead, samples, ghost, next_ghost
            )
        )
        solver.add(transition, _check_all(spec, "assumes", values))
        status = solver.check(z3.Not(_check_all(spec, "assertions", values)))
        if status == z3.unknown:
            return dict(
                verdict="UNKNOWN",
                checked_post_reset_depth=cycle - 1,
                attempted_post_reset_depth=cycle,
                reason=solver.reason_unknown(),
            )
        if status == z3.sat:
            assignment = solver.model()
            trace = [
                _concrete_step(assignment, model.word, spec, frame) for frame in frames
            ]
            if _verify_reachable_trace(model, spec, trace):
                for edge, step in enumerate(trace, start=1):
                    before = step["observations"]["before_edge"]
                    step.update(
                        edge=edge,
                        expected_deq_data=step["ghost_before"].get("ref_slot0")
                        if edge > 1 and step["ghost_before"].get("ref_count")
                        else None,
                        actual_deq_data=before.get("deq_data")
                        if edge > 1 and before.get("deq_valid")
                        else None,
                    )
                return dict(
                    verdict="COUNTEREXAMPLE",
                    checked_post_reset_depth=cycle,
                    reason=None,
                    counterexample=dict(edge=cycle + 1, trace=trace),
                )
            return dict(
                verdict="UNKNOWN",
                checked_post_reset_depth=cycle - 1,
                reason="reachable violation has no verified trace",
            )
        state, incoming, ghost = following, lookahead, next_ghost
    return dict(
        verdict="BOUNDED",
        checked_post_reset_depth=depth,
        reason="no reachable assertion violation within depth",
    )


def prove_induction(package, prop, *, depth=1, timeout_ms=None, stimulus_prefix=()):
    """Prove arbitrary-cycle safety after one active-high synchronous reset.

    Invariants use before-edge observations so they can be evaluated on either
    snapshot. Assumptions constrain normal steps, not the initial reset edge.
    On that edge ghost reset declarations establish the initial snapshot;
    slots without a reset value stay unconstrained. Later edges use ghost_update.
    ``depth`` bounds the fallback only and excludes the reset edge.
    ``stimulus_prefix`` supplies optional input maps starting at the reset
    edge. It constrains the fallback only; unspecified inputs remain free.

    The report keeps the three obligation verdicts and their CTIs under
    ``obligations``. Only ``counterexample.trace`` is replayable. Its ``outputs``
    use after_edge, as in verify(); ``observations`` retains the sampled phases.
    """
    if type(depth) is not int or depth < 0:
        raise ValueError("expected nonnegative post-reset depth")
    if timeout_ms is not None and (type(timeout_ms) is not int or timeout_ms < 0):
        raise ValueError("expected nonnegative timeout_ms")
    path, metadata = _package_model(package)
    inventory = _success(uclean.query_word_model(path))["signals"]
    types = _signal_types(inventory)
    spec, active, reads = _bind(prop, types, "before_edge")
    if (
        types.get("reset") != dict(width=1, signed=False)
        or inventory["reset"]["kind"] != "input"
    ):
        raise ValueError("induction requires a one-bit reset input")
    reads.add(("before_edge", "reset"))
    invariant_nodes = _root_nodes(
        spec["nodes"], active, (c["root"] for c in spec["invariants"])
    )
    for index in invariant_nodes:
        node = spec["nodes"][index]
        if node["op"] == "signal":
            if node["phase"] != "before_edge":
                raise ValueError(
                    "induction invariants must use before_edge observations"
                )
            reads.add(("next_before_edge", node["name"]))
    reads.update(
        (phase, name)
        for name, signal in inventory.items()
        if signal["kind"] == "output"
        for phase in ("before_edge", "after_edge")
    )
    for phase, name in reads:
        if phase not in inventory[name]["read_phases"]:
            raise ValueError(f"cannot read {name} at {phase}")
    model = _InductionModel(path, reads)
    stimulus = _stimulus_constraints(model.word, stimulus_prefix)
    state, next_state = (z3.FreshConst(model.state_sort) for _ in range(2))
    inputs, next_inputs = (z3.FreshConst(model.input_sort) for _ in range(2))
    transition, samples = model.step(state, inputs, next_state, next_inputs)
    ghost = _ghost_snapshot(spec)
    values = _property_values(spec, active, samples, ghost)
    next_ghost = _ghost_update(spec, values)
    reset_ghost = _reset_ghost(spec, ghost)
    init_values = _post_invariant_values(spec, invariant_nodes, samples, reset_ghost)
    next_values = _post_invariant_values(spec, invariant_nodes, samples, next_ghost)
    hyp = [
        transition,
        _check_all(spec, "invariants", values),
        _check_all(spec, "assumes", values),
    ]
    queries = {
        "init": [
            transition,
            model.init(state),
            samples["before_edge", "reset"] == 1,
            z3.Not(_check_all(spec, "invariants", init_values)),
        ],
        "preservation": [*hyp, z3.Not(_check_all(spec, "invariants", next_values))],
        "safety": [*hyp, z3.Not(_check_all(spec, "assertions", values))],
    }
    obligations = {}
    for name, query in queries.items():
        solver = _solver(timeout_ms)
        status = solver.check(*query)
        evidence = dict(
            verdict="PROVED", reason=None, witness=None, replay_eligible=False
        )
        if status == z3.sat:
            step = _InductionStep(
                state,
                inputs,
                next_state,
                next_inputs,
                samples,
                ghost,
                reset_ghost if name == "init" else next_ghost,
            )
            evidence.update(
                verdict="CTI",
                witness=_concrete_step(solver.model(), model.word, spec, step),
            )
        elif status == z3.unknown:
            evidence.update(verdict="UNKNOWN", reason=solver.reason_unknown())
        obligations[name] = evidence
    proved = all(result["verdict"] == "PROVED" for result in obligations.values())
    reachable = (
        None
        if proved
        else _reachability(model, spec, active, depth, timeout_ms, stimulus)
    )
    counterexample = reachable.get("counterexample") if reachable else None
    reason = None
    if reachable and not counterexample:
        incomplete = [
            f"{name}: {result['reason'] or result['verdict']}"
            for name, result in obligations.items()
            if result["verdict"] != "PROVED"
        ]
        reason = "; ".join([*incomplete, f"reachability: {reachable['reason']}"])
    return dict(
        engine="z3",
        verdict="PROVED"
        if proved
        else "COUNTEREXAMPLE"
        if counterexample
        else "UNKNOWN",
        depth=depth,
        timeout_ms=timeout_ms,
        obligations=obligations,
        reachability=reachable,
        model_fingerprint=metadata["build_fingerprint"],
        property_digest=hashlib.sha256(ir.to_json(spec).encode()).hexdigest(),
        default_sampling=spec["default_sampling"],
        checked_post_reset_depth=reachable["checked_post_reset_depth"]
        if reachable
        else 0,
        reason=reason,
        replay_eligible=counterexample is not None,
        counterexample=counterexample,
    )
