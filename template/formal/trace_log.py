"""Failure traces and replay artifacts for exported Picker DUTs."""
import ast
from collections import deque
from contextlib import contextmanager
import dis
from functools import lru_cache
import json
from pathlib import Path
import sys

import z3

from .register_history import WaveSamples, explain_reads, model_samples
from .failure_report import assertion_report
from .history_db import write_index


@lru_cache(maxsize=128)
def _read_sites(code):
    path = Path(code.co_filename)
    positions = {i.offset: i.positions for i in dis.get_instructions(code, show_caches=True)}
    slots = {}
    for stmt in ast.walk(ast.parse(path.read_text())):
        if not isinstance(stmt, ast.Return) or not isinstance(stmt.value, ast.Tuple):
            continue
        for slot, expr in enumerate(stmt.value.elts):
            if (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "int"
                    and len(expr.args) == 1 and not expr.keywords):
                expr = expr.args[0]
            if isinstance(expr, ast.Attribute) and expr.attr == "value":
                slots[(expr.lineno, expr.end_lineno, expr.col_offset, expr.end_col_offset)] = slot
    return {offset: slots[tuple(pos)] for offset, pos in positions.items() if tuple(pos) in slots}


class ReadTrace:
    def __init__(self, dut, root, ports):
        self.dut = dut
        self.root = root
        self.pins = {id(getattr(dut, name)): name for name in ports}
        self.pending = {}
        self.samples = deque(maxlen=512)

    def read(self, frame, pin, value):
        port = self.pins.get(id(pin))
        path = Path(frame.f_code.co_filename)
        if port is None or type(value) is not int or not path.is_relative_to(self.root) or not path.is_file():
            return
        try:
            slot = _read_sites(frame.f_code).get(frame.f_lasti)
        except (OSError, SyntaxError, UnicodeError):
            return
        if slot is not None:
            self.pending.setdefault(frame, {})[slot] = dict(
                port=port, value=value, step=int(self.dut.xclock.clk), file=str(path), line=frame.f_lineno)

    def returned(self, frame, event, value):
        if event == "return":
            reads = self.pending.pop(frame, None)
            if reads and type(value) is tuple and set(reads) == set(range(len(value))):
                if all(type(v) is int and reads[i]["value"] == v for i, v in enumerate(value)):
                    self.samples.append((value, reads))

    def checkpoint(self, path, line, locals_, edge):
        path = Path(path)
        node = next((n.test for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.Assert)
                     and n.lineno <= line <= n.end_lineno), None)
        yield dict(event="checkpoint", file=str(path), line=line, step=edge,
                   expression=ast.unparse(node) if node else None)
        if (isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq)
                and isinstance(node.left, ast.Name) and isinstance(node.comparators[0], ast.Name)):
            left = locals_.get(node.left.id)
            right = locals_.get(node.comparators[0].id)
            linked = False
            for value, reads in self.samples:
                if value is not left and value is not right:
                    continue
                other = right if value is left else left
                if type(other) is tuple and len(other) == len(value) and all(type(v) is int for v in other):
                    for slot, observed in reads.items():
                        yield dict(event="pin_read", **observed, slot=slot, compared_to=other[slot],
                                   mismatch=value[slot] != other[slot])
                    linked = True
            if linked:
                return
        yield dict(event="unresolved", reason="no retained direct tuple read linked to this comparison")


@contextmanager
def capture_reads(trace, pin_type):
    """Capture reads while simulation runs and restore the native class on exit."""
    if sys.getprofile() is not None:
        yield
        return
    original = vars(pin_type).get("__getattribute__")
    getter = pin_type.__getattribute__

    def get(pin, name):
        value = getter(pin, name)
        if name == "value":
            trace.read(sys._getframe(1), pin, value)
        return value

    pin_type.__getattribute__ = get
    try:
        sys.setprofile(trace.returned)
        yield
    finally:
        sys.setprofile(None)
        if original is None:
            del pin_type.__getattribute__
        else:
            pin_type.__getattribute__ = original


def complete_simulation_history(path, events, wave, clocks, edge, design):
    """Resolve mismatched reads after the simulator has finished writing its wave."""
    checkpoint = next(r for r in events if r["event"] == "checkpoint")
    checkpoint.update(backend=events[0]["backend"], nodeid=events[0]["nodeid"],
                      clocks=list(clocks), wave=str(wave) if wave else None)
    reads = [(i, r) for i, r in enumerate(events, 1) if r["event"] == "pin_read" and r["mismatch"]]
    if reads:
        try:
            if not wave or clocks != (design["clock"],):
                raise ValueError("need a continuous waveform and one bound design clock")
            samples = WaveSamples(wave, design["top"], clocks[0], edge)
            for i, r in reads:
                extend_history(events, design["top"], clocks[0], samples.value, edge,
                               (r["port"], r["step"], r["value"]), i)
        except (ImportError, OSError, ValueError, RuntimeError) as exc:
            events.append(dict(event="unresolved", reason=str(exc)))
    write_history(path, events)


def extend_history(events, top, clock, samples, edge, read, parent):
    # Keep the entire transitive RTL slice attached to its own sampled observation.
    for row in explain_reads(Path(__file__).parent, top, clock, samples, edge, [read]):
        events.append(dict(row, parent_id=parent))
        if row["event"] == "observation":
            parent = len(events)


def write_history(path, events):
    checkpoint = None
    for i, event in enumerate(events, 1):
        if event["event"] == "checkpoint":
            checkpoint = i
        elif checkpoint is not None:
            event.setdefault("parent_id", checkpoint)
    path.write_text("".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events))
    write_index(path.with_suffix(".sqlite"), events)


def record_failure(formal, predicate, result, model, directory, stem, history):
    root = Path(__file__).parent
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    witness = directory / (stem + ".json")
    witness.write_text(result.to_json())
    report = assertion_report(result, predicate, formal.design, root)
    log = directory / (stem + ".log")
    if history:
        events = [dict(event="checkpoint", backend="z3", location=predicate.location,
                       expression=predicate.expression, step=result.depth)]
        row = result.trace[-1]
        reads = [(pin, result.depth, row["after"][pin]) for pin in predicate.ports if pin in row["after"]]
        if getattr(predicate, "loop_indices", {}):
            events[0]["loop_indices"] = predicate.loop_indices
        if getattr(predicate, "sample", None) == "before_edge":
            events[0]["sample"] = "before_edge"
            for pin in predicate.ports:
                phase = "inputs" if pin in row["inputs"] else "before"
                events.append(dict(event="observation", port=pin, sample_step=result.depth,
                                   phase="before", sample_value=row[phase][pin]))
        else:
            for pin in predicate.ports:
                if pin in row["inputs"]:
                    events.append(dict(event="observation", port=pin, sample_step=result.depth,
                                       phase="before", sample_value=row["inputs"][pin]))
        if reads and getattr(predicate, "sample", None) != "before_edge":
            try:
                top = formal.design["top"]
                samples = model_samples(formal.model, top, model)
                for read in reads:
                    extend_history(events, top, result.clock, samples, result.depth, read, 1)
            except (ValueError, z3.Z3Exception) as exc:
                events.append(dict(event="unresolved", reason=str(exc)))
        path = directory / (stem + "-history.jsonl")
        write_history(path, events)
        report += f"\nRegister history: {path}\nPicker evidence: {path.with_suffix('.sqlite')}"
    log.write_text(report + "\n")
    return f"{report}\nFailure log: {log}\nReplay JSON: {witness}"
