"""Check external Python properties against a property-free uClean export."""

import hashlib
import json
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
    live = {check["root"] for group in ir.GROUPS for check in spec[group]}
    live.update(spec["ghost_update"].values())
    for index in reversed(order):
        if index in live:
            live.update(nodes[index]["args"])
    active = [j for j in order if j in live]
    reads = set()
    for index in active:
        n = nodes[index]
        if n["op"] == "signal":
            name = n["name"]
            if types.get(name) != spec["signals"][name]:
                raise ValueError(f"signal type mismatch: {name}")
            reads.add((n["phase"], name))
    return spec, active, reads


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
    package = getattr(package, "uclean_package", package)
    if hasattr(package, "model_path"):
        path = package.model_path
        metadata = package.metadata
    else:
        root = Path(package)
        if not (root / "uclean-export.json").exists():
            root = root / "uclean_package"
        metadata = json.loads((root / "uclean-export.json").read_text())
        path = root / metadata["model"]
    inventory = _success(uclean.query_word_model(path))["signals"]
    types = {
        name: dict(width=s["width"], signed=s["signed"])
        for name, s in inventory.items()
    }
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
    solver = z3.Solver()
    if timeout_ms is not None:
        if type(timeout_ms) is not int or timeout_ms < 0:
            raise ValueError("expected nonnegative timeout_ms")
        solver.set(timeout=timeout_ms)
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
    ghost = {}
    for decl in spec["ghost_state"]:
        width = decl["width"]
        ghost[decl["name"]] = (
            z3.BitVecVal(decl["reset_value"], width)
            if "reset_value" in decl
            else z3.FreshConst(z3.BitVecSort(width))
        )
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
        values = {}
        for index in active:
            node = spec["nodes"][index]
            values[index] = _evaluate(
                node,
                [values[j] for j in node["args"]],
                observations,
                ghost,
                spec["nodes"],
            )
        for assume in spec["assumes"]:
            solver.add(values[assume["root"]] == 1)
        ghost = {name: values[root] for name, root in spec["ghost_update"].items()}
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
