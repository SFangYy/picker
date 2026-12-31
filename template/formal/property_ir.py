"""Property IR v1. Node IDs index a flat batch. Operations use fixed-width
bitvectors and unsigned one-bit predicates. Integer declarations are unsigned;
use {"width": n, "signed": True} for signed two's-complement values.

Sample maps are keyed by phase, then signal name (including indices, e.g.
"data[3]"). Ghost updates reference the old snapshot, including explicit holds.
The evaluator reports each judgment group separately; passed is assertion-only.
"""

import ast
import inspect
import json
import operator
import textwrap
from typing import Protocol

PHASES = {
    "before": "before_edge",
    "after": "after_edge",
    "next_before": "next_before_edge",
}
GROUPS = ("assertions", "covers", "assumes", "invariants", "obligations")


class BatchBuilder(Protocol):
    """Native adapters must retain batch order and zero-based node IDs."""

    def submit(self, nodes: list[dict]) -> list[dict]: ...


class PythonBatchBuilder:
    def submit(self, nodes):
        return nodes


def compile_property(
    source_or_fn,
    signals,
    *,
    filename="<property>",
    default_sampling="before_edge",
    builder=None,
):
    source = source_or_fn
    offset = indent = 0
    if inspect.isfunction(source):
        filename = inspect.getsourcefile(source)
        lines, start = inspect.getsourcelines(source)
        offset = start - 1
        source = textwrap.dedent("".join(lines))
        indent = len(lines[0]) - len(source.splitlines(True)[0])
    functions = [
        s
        for s in ast.parse(source, str(filename)).body
        if isinstance(s, ast.FunctionDef)
    ]
    if len(functions) != 1:
        raise ValueError("expected one property function")
    fn = functions[0]
    inputs = {arg.arg for arg in fn.args.posonlyargs + fn.args.args}
    filename = str(filename)
    ir = dict(
        schema_version=1,
        signals={
            k: {"width": v, "signed": False} if type(v) is int else v
            for k, v in signals.items()
        },
        default_sampling=default_sampling,
        ghost_state=[],
        ghost_update={},
        **{k: [] for k in GROUPS},
    )
    nodes = []

    def loc(s):
        return {
            "file": filename,
            "line": s.lineno + offset,
            "col": s.col_offset + indent,
            "snippet": ast.get_source_segment(source, s),
        }

    def emit(s, op, width, signed, args=(), **fields):
        if slots:
            fields["slot"] = list(slots.values())[-1]
        nodes.append(
            dict(
                op=op,
                width=width,
                signed=signed,
                args=list(args),
                source_loc=loc(s),
                **fields,
            )
        )
        return len(nodes) - 1

    env = {}
    slots = {}

    def error(s, message):
        pos = loc(s)
        raise ValueError(
            f"{filename}:{pos['line']}:{pos['col']}: {message}: {pos['snippet']}"
        )

    def typed(s, ref, expected):
        if expected and value_type(nodes[ref]) != expected:
            error(s, "width or signedness mismatch")
        return ref

    def literal(s):
        return (
            isinstance(s, ast.Constant)
            or isinstance(s, ast.Name)
            and (s.id in slots or isinstance(env.get(s.id), ast.Constant))
        )

    def pair(left, right, expected):
        # Unsized literals take their type from the other operand.
        if literal(left):
            ref = expr(right, expected)
            return [expr(left, value_type(nodes[ref])), ref]
        ref = expr(left, expected)
        return [ref, expr(right, value_type(nodes[ref]))]

    def expr(s, expected=None):
        if isinstance(s, ast.Name) and s.id in slots:
            return expr(ast.copy_location(ast.Constant(slots[s.id]), s), expected)
        if isinstance(s, ast.Name) and s.id in inputs and s.id not in env:
            return read_signal(s, s.id, default_sampling, expected)
        if isinstance(s, ast.Name) and s.id not in env:
            error(s, "undefined local")
        if isinstance(s, ast.Name) and s.id in env:
            ref = env[s.id]
            if isinstance(ref, ast.Constant):
                result = expr(ref, expected)
                env[s.id] = result
                return result
            return typed(s, ref, expected)
        if isinstance(s, ast.Constant) and type(s.value) in (int, bool):
            if not expected:
                error(s, "ambiguous width or signedness")
            try:
                check_value(int(s.value), {"width": expected[0], "signed": expected[1]})
            except ValueError as exc:
                error(s, str(exc))
            return emit(s, "const", *expected, value=int(s.value))
        if (
            isinstance(s, ast.UnaryOp)
            and isinstance(s.op, ast.USub)
            and isinstance(s.operand, ast.Constant)
            and type(s.operand.value) is int
        ):
            return expr(ast.copy_location(ast.Constant(-s.operand.value), s), expected)
        if isinstance(s, ast.BoolOp):
            op = "and" if isinstance(s.op, ast.And) else "or"
            root = expr(s.values[0], BOOL)
            for item in s.values[1:]:
                root = emit(s, op, *BOOL, [root, expr(item, BOOL)])
            return typed(s, root, expected)
        if isinstance(s, ast.UnaryOp) and type(s.op) in UNARY:
            arg = expr(s.operand, BOOL if isinstance(s.op, ast.Not) else expected)
            return emit(s, UNARY[type(s.op)], *value_type(nodes[arg]), [arg])
        if isinstance(s, ast.Compare) and len(s.ops) == 1 and type(s.ops[0]) in CMP:
            return typed(
                s,
                emit(
                    s, CMP[type(s.ops[0])], *BOOL, pair(s.left, s.comparators[0], None)
                ),
                expected,
            )
        if isinstance(s, ast.BinOp):
            if isinstance(s.op, ast.Mod):
                if (
                    not isinstance(s.right, ast.Constant)
                    or type(s.right.value) is not int
                ):
                    error(s, "expected power of two")
                modulus = s.right.value
                if modulus < 2 or modulus & (modulus - 1):
                    error(s, "expected power of two")
                width = modulus.bit_length() - 1
                if expected and expected != (width, False):
                    error(s, "modulus result width mismatch")
                arg = expr(s.left)
                if nodes[arg]["signed"] or nodes[arg]["width"] < width:
                    error(
                        s,
                        "expected unsigned operand at least as wide as modulus result",
                    )
                return emit(s, "wrap", width, False, [arg])
            if type(s.op) in BIN:
                args = pair(s.left, s.right, expected)
                if (
                    isinstance(s.op, (ast.LShift, ast.RShift))
                    and nodes[args[1]]["signed"]
                ):
                    error(s, "expected unsigned shift distance")
                return emit(s, BIN[type(s.op)], *value_type(nodes[args[0]]), args)
        phase = default_sampling
        if (
            isinstance(s, ast.Call)
            and isinstance(s.func, ast.Name)
            and s.func.id in PHASES
            and len(s.args) == 1
            and not s.keywords
        ):
            phase = PHASES[s.func.id]
            s = s.args[0]
        if isinstance(s, ast.Subscript) and isinstance(s.value, ast.Attribute):
            index = static(s.slice)
            s = ast.copy_location(
                ast.Attribute(value=s.value.value, attr=f"{s.value.attr}[{index}]"), s
            )
        if isinstance(s, ast.Name) and s.id in inputs and s.id not in env:
            return read_signal(s, s.id, phase, expected)
        if (
            isinstance(s, ast.Attribute)
            and isinstance(s.value, ast.Name)
            and s.value.id == "dut"
            and "dut" in inputs
        ):
            return read_signal(s, s.attr, phase, expected)
        error(s, "unsupported expression")

    def read_signal(s, name, phase, expected):
        if name not in ir["signals"]:
            error(s, "unknown signal")
        decl = ir["signals"][name]
        try:
            fields(decl, "width signed")
            value_type(decl)
        except ValueError as exc:
            error(s, str(exc))
        return typed(s, emit(s, "signal", **decl, name=name, phase=phase), expected)

    def static(s):
        if isinstance(s, ast.Constant) and type(s.value) is int:
            return s.value
        if isinstance(s, ast.Name) and s.id in slots:
            return slots[s.id]
        error(s, "expected static integer")

    def guarded(s, guard, ref):
        return ref if guard is None else emit(s, "and", *BOOL, [guard, ref])

    def judgment(stmt, guard, group, test):
        root = expr(test, BOOL)
        if guard is not None:
            if group == "assertions":
                guard = emit(stmt, "not", *BOOL, [guard])
                root = emit(stmt, "or", *BOOL, [guard, root])
            else:
                root = emit(stmt, "and", *BOOL, [guard, root])
        check = {"root": root, "source_loc": loc(stmt)}
        if slots:
            check["slot"] = next(reversed(slots.values()))
        ir[group].append(check)

    def local_key(target):
        if target.id in slots or target.id in {"dut", "range", "cover", *PHASES}:
            error(target, "reserved binding")
        return target.id

    def block(body, guard=None):
        for stmt in body:
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
            ):
                key = local_key(stmt.targets[0])
                expected = (
                    value_type(nodes[env[key]]) if type(env.get(key)) is int else None
                )
                if (
                    not expected
                    and isinstance(stmt.value, ast.Constant)
                    and type(stmt.value.value) is int
                ):
                    env[key] = stmt.value
                else:
                    env[key] = expr(stmt.value, expected)
            elif (
                isinstance(stmt, ast.AugAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.target.id in env
            ):
                env[stmt.target.id] = expr(
                    ast.copy_location(ast.BinOp(stmt.target, stmt.op, stmt.value), stmt)
                )
            elif (
                isinstance(stmt, ast.For)
                and isinstance(stmt.target, ast.Name)
                and not stmt.orelse
                and isinstance(stmt.iter, ast.Call)
                and isinstance(stmt.iter.func, ast.Name)
                and stmt.iter.func.id == "range"
                and not stmt.iter.keywords
                and 1 <= len(stmt.iter.args) <= 3
            ):
                key = local_key(stmt.target)
                bounds = [static(arg) for arg in stmt.iter.args]
                if len(bounds) == 3 and bounds[2] == 0:
                    error(stmt.iter, "zero range step")
                for i in range(*bounds):
                    slots[key] = i
                    block(stmt.body, guard)
                slots.pop(key, None)
            elif isinstance(stmt, ast.If):
                cond = expr(stmt.test, (1, False))
                old = env.copy()
                block(stmt.body, guarded(stmt, guard, cond))
                yes = env.copy()
                env.clear()
                env.update(old)
                block(
                    stmt.orelse, guarded(stmt, guard, emit(stmt, "not", *BOOL, [cond]))
                )
                no = env.copy()
                env.clear()
                for key, left in yes.items():
                    if key not in no:
                        continue  # Only definitely assigned locals survive a merge.
                    right = no[key]
                    if left == right:
                        env[key] = left
                        continue
                    if isinstance(left, ast.Constant):
                        if isinstance(right, ast.Constant):
                            error(stmt, "ambiguous branch width")
                        left = expr(left, value_type(nodes[right]))
                    kind = value_type(nodes[left])
                    if isinstance(right, ast.Constant):
                        right = expr(right, kind)
                    env[key] = emit(
                        stmt, "mux", *kind, [cond, left, typed(stmt, right, kind)]
                    )
            elif isinstance(stmt, ast.Assert) and stmt.msg is None:
                judgment(stmt, guard, "assertions", stmt.test)
            elif (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Call)
                and isinstance(stmt.value.func, ast.Name)
                and stmt.value.func.id == "cover"
                and len(stmt.value.args) == 1
                and not stmt.value.keywords
            ):
                judgment(stmt, guard, "covers", stmt.value.args[0])
            else:
                error(stmt, "unsupported statement")

    if inputs.intersection({"range", "cover", *PHASES}):
        error(fn, "reserved helper name")
    block(fn.body)
    for ref in env.values():
        if isinstance(ref, ast.Constant):
            error(ref, "ambiguous width or signedness")
    ir["nodes"] = (builder or PythonBatchBuilder()).submit(nodes)
    validate_property_ir(ir)
    return ir


def require(condition, message):
    if not condition:
        raise ValueError(message)


def fields(obj, required, optional=""):
    require(type(obj) is dict, "expected object")
    if "slot" in obj and "slot" in optional.split():
        require(type(obj["slot"]) is int, "invalid slot")
    missing = set(required.split()) - obj.keys()
    extra = obj.keys() - set((required + " " + optional).split())
    require(not missing and not extra, f"missing {missing}, unsupported fields {extra}")


def value_type(obj):
    width = obj["width"]
    require(
        type(width) is int and width > 0 and type(obj["signed"]) is bool,
        "invalid width or signedness",
    )
    return width, obj["signed"]


def location(loc):
    fields(loc, "file line col snippet")
    require(
        all(type(loc[k]) is str for k in ("file", "snippet"))
        and all(type(loc[k]) is int for k in ("line", "col"))
        and loc["line"] > 0
        and loc["col"] >= 0,
        "invalid source_loc",
    )


def order(nodes):
    # Kahn traversal covers disconnected nodes as well as judgment roots.
    users = [[] for _ in nodes]
    pending = []
    for i, n in enumerate(nodes):
        pending.append(len(n["args"]))
        for ref in n["args"]:
            require(
                type(ref) is int and 0 <= ref < len(nodes), "invalid node reference"
            )
            users[ref].append(i)
    ready = [i for i, count in enumerate(pending) if not count]
    for i in ready:
        for user in users[i]:
            pending[user] -= 1
            if not pending[user]:
                ready.append(user)
    require(len(ready) == len(nodes), "node cycle")
    return ready


def validate_property_ir(ir):
    fields(
        ir,
        "schema_version signals default_sampling nodes ghost_state ghost_update "
        + " ".join(GROUPS),
    )
    require(
        type(ir["schema_version"]) is int and ir["schema_version"] == 1,
        "unsupported schema_version",
    )
    require(ir["default_sampling"] in PHASES.values(), "invalid default_sampling")
    signals = ir["signals"]
    require(type(signals) is dict, "invalid signals")
    for name, decl in signals.items():
        require(type(name) is str and name, "invalid signal name")
        fields(decl, "width signed")
        value_type(decl)
    ghosts = {}
    require(type(ir["ghost_state"]) is list, "invalid ghost_state")
    for decl in ir["ghost_state"]:
        fields(decl, "name width signed", "reset_value")
        name = decl["name"]
        require(
            type(name) is str and name and name not in ghosts,
            "invalid or duplicate ghost name",
        )
        ghosts[name] = value_type(decl)
        if "reset_value" in decl:
            check_value(decl["reset_value"], decl)
    updates = ir["ghost_update"]
    require(
        type(updates) is dict and updates.keys() == ghosts.keys(),
        "incomplete ghost_update",
    )
    nodes = ir["nodes"]
    require(type(nodes) is list, "invalid nodes")
    for n in nodes:
        require(type(n) is dict, "invalid node")
        op = n.get("op")
        require(type(op) is str and op in OPS, f"unsupported op {op}")
        fields(
            n,
            "op args width signed source_loc "
            + {"signal": "name phase", "const": "value", "ghost": "name"}.get(op, ""),
            "slot",
        )
        location(n["source_loc"])
        require(
            type(n["args"]) is list and len(n["args"]) == OPS[op][0],
            "wrong operand count",
        )
        kind = value_type(n)
        if op == "signal":
            require(n["phase"] in PHASES.values(), "invalid phase")
            require(type(n["name"]) is str and n["name"] in signals, "unknown signal")
            require(kind == value_type(signals[n["name"]]), "signal type mismatch")
        if op == "ghost":
            require(
                type(n["name"]) is str and ghosts.get(n["name"]) == kind,
                "invalid ghost read",
            )
        if op == "const":
            check_value(n["value"], n)
    indices = order(nodes)
    for i in indices:
        n = nodes[i]
        op = n["op"]
        types = [value_type(nodes[j]) for j in n["args"]]
        kind = value_type(n)
        if op == "mux":
            require(types == [(1, False), kind, kind], "invalid mux operands")
        elif op == "wrap":
            require(
                not kind[1] and not types[0][1] and types[0][0] >= kind[0],
                "invalid unsigned wrap",
            )
        elif op in CMP.values():
            require(kind == (1, False) and types[0] == types[1], "invalid comparison")
        else:
            require(op not in ("shl", "shr") or not kind[1], "expected unsigned shift")
            require(all(t == kind for t in types), "operand type mismatch")
            require(
                op not in ("not", "and", "or") or kind == (1, False), "expected boolean"
            )
    for name, ref in updates.items():
        require(
            type(ref) is int
            and 0 <= ref < len(nodes)
            and value_type(nodes[ref]) == ghosts[name],
            "invalid ghost_update reference or type",
        )
    for group in GROUPS:
        require(type(ir[group]) is list, f"invalid {group}")
        for check in ir[group]:
            fields(
                check,
                "root source_loc kind" if group == "obligations" else "root source_loc",
                "slot",
            )
            if group == "obligations":
                require(
                    check["kind"] in ("init", "preservation", "safety", "reachability"),
                    "invalid obligation kind",
                )
            location(check["source_loc"])
            root = check["root"]
            require(
                type(root) is int and 0 <= root < len(nodes), "invalid root reference"
            )
            require(value_type(nodes[root]) == (1, False), "expected boolean judgment")
    return indices


def to_json(ir):
    validate_property_ir(ir)
    return json.dumps(ir, allow_nan=False)


def from_json(text):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "duplicate JSON field")
        return obj

    ir = json.loads(text, object_pairs_hook=unique)
    validate_property_ir(ir)
    return ir


BOOL = (1, False)
BIN = {
    ast.Add: "add",
    ast.Sub: "sub",
    ast.Mult: "mul",
    ast.BitAnd: "band",
    ast.BitOr: "bor",
    ast.BitXor: "xor",
    ast.LShift: "shl",
    ast.RShift: "shr",
}
UNARY = {ast.Not: "not", ast.Invert: "invert", ast.USub: "neg"}
CMP = {
    ast.Eq: "eq",
    ast.NotEq: "ne",
    ast.Lt: "lt",
    ast.LtE: "le",
    ast.Gt: "gt",
    ast.GtE: "ge",
}
OPS = {
    "and": (2, operator.and_),
    "or": (2, operator.or_),
    "invert": (1, operator.invert),
    "neg": (1, operator.neg),
    "ne": (2, operator.ne),
    "lt": (2, operator.lt),
    "le": (2, operator.le),
    "gt": (2, operator.gt),
    "ge": (2, operator.ge),
    "sub": (2, operator.sub),
    "mul": (2, operator.mul),
    "band": (2, operator.and_),
    "bor": (2, operator.or_),
    "xor": (2, operator.xor),
    "shl": (2, operator.lshift),
    "shr": (2, operator.rshift),
    "ghost": (0, None),
    "signal": (0, None),
    "const": (0, None),
    "not": (1, operator.not_),
    "eq": (2, operator.eq),
    "add": (2, operator.add),
    "wrap": (1, operator.pos),
    "mux": (3, lambda cond, yes, no: yes if cond else no),
}


def check_value(value, decl):
    width, signed = value_type(decl)
    require(
        type(value) is int and (signed or value >= 0),
        "expected integer with declared signedness",
    )
    magnitude = value if value >= 0 else ~value
    require(magnitude.bit_length() <= width - signed, f"value {value} out of range")
    return value


def evaluate_property_ir(ir, sample, ghost_state=None):
    indices = validate_property_ir(ir)
    values = [None] * len(indices)
    if ghost_state is None:
        ghost_state = sample.get("ghost_state", {})
    require(
        type(ghost_state) is dict and ghost_state.keys() == ir["ghost_update"].keys(),
        "missing or unknown ghost snapshot",
    )
    for decl in ir["ghost_state"]:
        check_value(ghost_state[decl["name"]], decl)
    for i in indices:
        n = ir["nodes"][i]
        op = n["op"]
        if op == "signal":
            frame = sample.get(n["phase"])
            require(
                type(frame) is dict and n["name"] in frame,
                f"missing {n['phase']} sample for {n['name']}",
            )
            value = check_value(frame[n["name"]], n)
        elif op == "ghost":
            value = ghost_state[n["name"]]
        elif op == "const":
            value = n["value"]
        else:
            width = n["width"]
            args = [values[j] for j in n["args"]]
            if op in ("shl", "shr") and args[1] >= width:
                value = 0
            else:
                value = int(OPS[op][1](*args))
            value %= 1 << width
            if n["signed"] and value >= 1 << (width - 1):
                value -= 1 << width
        values[i] = value
    result = {group: [bool(values[c["root"]]) for c in ir[group]] for group in GROUPS}
    result["failures"] = [
        c for c, ok in zip(ir["assertions"], result["assertions"]) if not ok
    ]
    result["ghost_update"] = {k: values[v] for k, v in ir["ghost_update"].items()}
    result["passed"] = not result["failures"]
    return result
