"""Portable inputs and reference evidence for the M1 prototype regressions."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory


_SOURCE_NAMES = {
    f"{design}_{variant}.{extension}"
    for design in ("count", "fifo")
    for variant in ("good", "fault")
    for extension in ("sv", "fir")
}
_LOCAL_PATH = re.compile(
    r"(?<![\w/\\])(?:~[/\\]|\$\{?HOME\}?[/\\]|[a-z]:[/\\]|"
    r"[/\\]{2}\w|/(?:home|Users|root|tmp|private|mnt|opt|workspace)s?[/\\])",
    re.IGNORECASE,
)
_REFERENCE_FIELDS = (
    "sources",
    "config",
    "sampling",
    "initial",
    "assume",
    "verdicts",
    "regressions",
)


def _check_portable(text, label):
    if _LOCAL_PATH.search(text):
        raise ValueError(f"Non-portable path in {label}")


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _json_digest(value):
    canonical = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return _sha256(canonical.encode("utf-8"))


def _manifest_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"Duplicate manifest key: {key}")
        value[key] = item
    return value


def load_manifest(root):
    """Load the versioned manifest and verify the digest of each fixture source."""
    root = Path(root)
    manifest = json.loads(
        (root / "manifest.json").read_text(encoding="utf-8"),
        object_pairs_hook=_manifest_object,
    )
    if not isinstance(manifest, dict):
        raise ValueError("M1 manifest must be a JSON object")
    _check_portable(
        json.dumps(manifest, ensure_ascii=False).replace("\\\\", "\\"), "manifest"
    )
    if any(
        type(manifest.get(field)) is not int or manifest[field] != 1
        for field in ("schema_version", "fixture_version")
    ):
        raise ValueError("Unsupported M1 fixture version")
    sources = manifest.get("sources")
    if not isinstance(sources, dict) or set(sources) != _SOURCE_NAMES:
        raise ValueError("Unexpected or missing source names in manifest")
    for name, digest in sources.items():
        source = root / name
        if source.is_symlink():
            raise ValueError(f"Non-portable path in {name}: symbolic link")
        try:
            data = source.read_bytes()
        except FileNotFoundError as exc:
            raise ValueError(f"Missing fixture source: {name}") from exc
        _check_portable(data.decode("utf-8", errors="replace"), name)
        if _sha256(data) != digest:
            raise ValueError(f"Source SHA-256 mismatch: {name}")
    reference = manifest.get("prototype_reference")
    if not isinstance(reference, dict) or reference.get("kind") != "reference-only":
        raise ValueError("M1 prototype evidence must be reference-only")
    digests = reference.get("digests")
    if not isinstance(digests, dict):
        raise ValueError("Missing prototype reference digests")
    for field in _REFERENCE_FIELDS:
        if field not in manifest or digests.get(field) != _json_digest(manifest[field]):
            raise ValueError(f"Stale prototype reference: {field} SHA-256 mismatch")
    return manifest


@dataclass(frozen=True)
class Result:
    verdict: str
    edge: int | None = None
    signal: str | None = None
    expected: int | None = None
    actual: int | None = None
    inputs: tuple[dict[str, int], ...] = ()


def _yosys_model(root, top, digest):
    name = f"{top}.sv"
    source = (root / name).read_bytes()
    if _sha256(source) != digest:
        raise ValueError(f"Source SHA-256 mismatch: {name}")
    with TemporaryDirectory(prefix="picker-m1-") as work:
        folder = Path(work)
        (folder / name).write_bytes(source)
        script = f"read_verilog -sv {name}; prep -top {top}; write_smt2 -stbv -wires model.smt2"
        process = subprocess.run(
            ["yosys", "-Qq", "-p", script],
            cwd=folder,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if process.returncode:
            raise RuntimeError(f"Yosys failed for {top}: {process.stderr.strip()}")
        return (folder / "model.smt2").read_text(encoding="utf-8")


class _Transition:
    """Bind the documented Yosys SMT2 accessors as reusable Z3 expressions."""

    def __init__(self, smt, top, signals, z3):
        self.z3 = z3
        commands = [
            f"(declare-const present |{top}_s|)",
            f"(declare-const successor |{top}_s|)",
            "(declare-const step Bool)",
            # These equalities extract expressions from the parser; they are not solver constraints.
            "(assert (= present successor))",
            f"(assert (= |step| (|{top}_t| present successor)))",
        ]
        for name, width in signals.items():
            sort = "Bool" if width == 1 else f"(_ BitVec {width})"
            commands.append(f"(declare-const |pin {name}| {sort})")
            commands.append(f"(assert (= |pin {name}| (|{top}_n {name}| present)))")
        state_symbols, step, *pin_bindings = z3.parse_smt2_string(
            smt + "\n" + "\n".join(commands)
        )
        self.present, self.successor = state_symbols.children()
        self.transition = step.arg(1)
        self.signals = {
            name: equality.arg(1) for name, equality in zip(signals, pin_bindings)
        }

    def frame(self):
        return self.z3.FreshConst(self.present.sort(), "edge")

    def step(self, before, after):
        return self.z3.substitute(
            self.transition, (self.present, before), (self.successor, after)
        )

    def at(self, frame, name):
        return self.z3.substitute(self.signals[name], (self.present, frame))


@dataclass(frozen=True)
class _Queue:
    """Reference queue in logical order, independent of RTL pointer/storage layout."""

    size: object
    head: object
    tail: object

    def interface(self):
        return self.size < 2, self.size != 0, self.head

    def advance(self, z3, valid, data, dequeue_ready):
        space, nonempty, _ = self.interface()
        push = z3.And(valid, z3.Or(space, dequeue_ready))
        pop = z3.And(nonempty, dequeue_ready)
        remaining = self.size - z3.If(pop, 1, 0)
        front = z3.If(pop, self.tail, self.head)
        return _Queue(
            remaining + z3.If(push, 1, 0),
            z3.If(z3.And(push, remaining == 0), data, front),
            z3.If(z3.And(push, remaining == 1), data, self.tail),
        )


class Prototype:
    """Run reference checks against a digest-verified snapshot of the fixtures."""

    def __init__(self, root, design):
        import z3

        root = Path(root)
        manifest = load_manifest(root)
        if f"{design}.sv" not in _SOURCE_NAMES:
            raise ValueError(f"Unsupported M1 prototype design: {design}")
        self.z3 = z3
        self._assume = manifest["assume"]
        self.is_fifo = design.startswith("fifo_")
        if self.is_fifo:
            self.inputs = {"reset": 1, "enq_valid": 1, "enq_data": 8, "deq_ready": 1}
            outputs = {"enq_ready": 1, "deq_valid": 1, "deq_data": 8}
            internals = {"count": 2, "rptr": 1, "wptr": 1, "slot0": 8, "slot1": 8}
        else:
            self.inputs = {"reset": 1, "en": 1}
            outputs = {"count": 8}
            internals = {}
        signals = self.inputs | outputs | internals
        smt = _yosys_model(root, design, manifest["sources"][f"{design}.sv"])
        self.model = _Transition(smt, design, signals, z3)

    def _count_expected(self, frame):
        at = self.model.at
        count = at(frame, "count")
        return self.z3.If(
            at(frame, "reset"),
            0,
            self.z3.If(at(frame, "en"), count + 1, count),
        )

    def _reset_trace(self, depth):
        if type(depth) is not int or depth < 0:
            raise ValueError("Post-reset depth must be a nonnegative integer")
        solver = self.z3.Solver()
        frames = [self.model.frame() for _ in range(depth + 2)]
        for index, (before, after) in enumerate(zip(frames, frames[1:])):
            reset = self._assume[
                "reset_on_edge_1" if index == 0 else "reset_after_edge_1"
            ]
            solver.add(
                self.model.step(before, after),
                self.model.at(before, "reset") == bool(reset),
            )
        return solver, frames

    def _value(self, model, expr):
        value = model.eval(expr, model_completion=True)
        return (
            int(self.z3.is_true(value)) if self.z3.is_bool(value) else value.as_long()
        )

    def _drive(self, solver, frame, inputs):
        if inputs.keys() != self.inputs.keys():
            raise ValueError(f"Stimulus must specify {', '.join(self.inputs)}")
        for name, width in self.inputs.items():
            value = inputs[name]
            if not isinstance(value, int) or not 0 <= value < (1 << width):
                raise ValueError(
                    f"Stimulus for {name} must be an unsigned {width}-bit integer"
                )
            solver.add(
                self.model.at(frame, name) == (bool(value) if width == 1 else value)
            )

    def _fixed_trace(self, stimulus):
        if not stimulus:
            raise ValueError("Stimulus must include the reset edge")
        solver, frames = self._reset_trace(len(stimulus) - 1)
        for frame, inputs in zip(frames, stimulus):
            self._drive(solver, frame, inputs)
        if solver.check() != self.z3.sat:
            raise ValueError("Stimulus is inconsistent with the reset assumptions")
        return solver, frames

    def fifo_ready_observations(self, stimulus, edge):
        """Return before-edge, held-input after-edge, and next-before-edge ready."""
        if not self.is_fifo or not 2 <= edge < len(stimulus):
            raise ValueError(
                "FIFO observation requires a post-reset edge and its successor"
            )
        solver, frames = self._fixed_trace(stimulus)
        before, next_before = frames[edge - 1 : edge + 1]
        after = self.model.frame()
        solver.add(self.model.step(before, after))
        self._drive(solver, after, stimulus[edge - 1])
        if solver.check() != self.z3.sat:
            raise RuntimeError("Could not evaluate the held-input FIFO observation")
        model = solver.model()
        return tuple(
            self._value(model, self.model.at(frame, "enq_ready"))
            for frame in (before, after, next_before)
        )

    def _witness(self, solver, frames, edge, signal, expected, actual):
        model = solver.model()
        inputs = tuple(
            {
                name: self._value(model, self.model.at(frame, name))
                for name in self.inputs
            }
            for frame in frames[:edge]
        )
        return Result(
            "COUNTEREXAMPLE",
            edge,
            signal,
            self._value(model, expected),
            self._value(model, actual),
            inputs,
        )

    def _fifo_violations(self, before, queue):
        at = self.model.at
        space, valid, head = queue.interface()
        ready = self.z3.Or(space, at(before, "deq_ready"))
        for name, expected, guard in (
            ("enq_ready", ready, True),
            ("deq_valid", valid, True),
            ("deq_data", head, valid),
        ):
            actual = at(before, name)
            yield name, expected, actual, self.z3.And(guard, expected != actual)

    def _advance_queue(self, before, queue):
        return queue.advance(
            self.z3,
            *(
                self.model.at(before, name)
                for name in ("enq_valid", "enq_data", "deq_ready")
            ),
        )

    def _empty_queue(self):
        return _Queue(
            self.z3.IntVal(0), self.z3.BitVecVal(0, 8), self.z3.BitVecVal(0, 8)
        )

    def _violations(self, frames):
        if self.is_fifo:
            queue = self._empty_queue()
            # Edge 1 samples unconstrained pre-reset state, so checking starts at edge 2.
            for edge, before in enumerate(frames[1:-1], start=2):
                for violation in self._fifo_violations(before, queue):
                    yield edge, *violation
                queue = self._advance_queue(before, queue)
        else:
            for edge, (before, after) in enumerate(zip(frames, frames[1:]), start=1):
                expected = self._count_expected(before)
                actual = self.model.at(after, "count")
                yield edge, "count", expected, actual, expected != actual

    def bounded(self, depth):
        """Find the earliest reachable interface violation, or pass the bound."""
        return self._check_trace(*self._reset_trace(depth))

    def replay(self, stimulus):
        """Check a fixed sequence of input rows, including its initial reset edge."""
        return self._check_trace(*self._fixed_trace(stimulus))

    def _check_trace(self, solver, frames):
        for edge, name, expected, actual, violation in self._violations(frames):
            solver.push()
            solver.add(violation)
            status = solver.check()
            if status == self.z3.sat:
                return self._witness(solver, frames, edge, name, expected, actual)
            if status == self.z3.unknown:
                return Result("UNKNOWN")
            solver.pop()
        return Result("BOUNDED")

    def cover_count(self, target, depth):
        """Find the first matching occupancy/value after reset or a post-reset edge."""
        if type(target) is not int or not 0 <= target < (4 if self.is_fifo else 256):
            raise ValueError("Cover target does not fit the count signal")
        solver, frames = self._reset_trace(depth)
        for edge, after in enumerate(frames[1:], start=1):
            solver.push()
            solver.add(self.model.at(after, "count") == target)
            status = solver.check()
            if status == self.z3.sat:
                return Result("COVERED", edge=edge, signal="count", actual=target)
            if status == self.z3.unknown:
                return Result("UNKNOWN")
            solver.pop()
        return Result("UNREACHED")

    def _queue_invariant(self, frame, queue):
        z3, at = self.z3, self.model.at
        rptr, wptr = at(frame, "rptr"), at(frame, "wptr")
        slot0, slot1 = at(frame, "slot0"), at(frame, "slot1")
        return z3.And(
            0 <= queue.size,
            queue.size <= 2,
            z3.BV2Int(at(frame, "count")) == queue.size,
            (rptr != wptr) == (queue.size == 1),
            z3.Implies(queue.size > 0, queue.head == z3.If(rptr, slot1, slot0)),
            z3.Implies(queue.size == 2, queue.tail == z3.If(rptr, slot0, slot1)),
        )

    def _fifo_step_violation(self, solver, before, after):
        z3 = self.z3
        queue = _Queue(
            z3.FreshInt("size"),
            z3.FreshConst(z3.BitVecSort(8), "head"),
            z3.FreshConst(z3.BitVecSort(8), "tail"),
        )
        solver.add(
            self.model.at(before, "reset") == bool(self._assume["induction_reset"])
        )
        solver.add(self._queue_invariant(before, queue))
        return z3.Or(
            *(violation for _, _, _, violation in self._fifo_violations(before, queue)),
            z3.Not(self._queue_invariant(after, self._advance_queue(before, queue))),
        )

    def inductive_step(self):
        """Check the induction obligation from arbitrary state, independently of reachability."""
        before, after = self.model.frame(), self.model.frame()
        solver = self.z3.Solver()
        solver.add(self.model.step(before, after))
        if self.is_fifo:
            solver.add(self._fifo_step_violation(solver, before, after))
        else:
            solver.add(self._count_expected(before) != self.model.at(after, "count"))
        status = solver.check()
        if status == self.z3.sat:
            return Result("CTI")
        if status == self.z3.unknown:
            return Result("UNKNOWN")
        # This is the step alone. Only prove() combines it with a reset base.
        return None

    def prove(self, depth):
        """Combine bounded reachability and an induction check into a final safety verdict."""
        reachable = self.bounded(depth)
        if reachable.verdict != "BOUNDED":
            return reachable
        if self.is_fifo:
            solver, frames = self._reset_trace(0)
            solver.add(
                self.z3.Not(self._queue_invariant(frames[1], self._empty_queue()))
            )
            if solver.check() != self.z3.unsat:
                return Result("UNKNOWN")
        return Result("PROVED" if self.inductive_step() is None else "UNKNOWN")
