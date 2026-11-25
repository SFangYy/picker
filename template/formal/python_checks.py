"""Translate Python assertions and coverage goals into edge predicates."""
import ast
import copy
import inspect
import logging
import operator
import textwrap

import z3


def cover(name, condition):
    """Record whether this concrete sample reached a named coverage goal."""
    hit = bool(condition)
    logging.getLogger("picker.cover").info("%s: %s", name, "hit" if hit else "miss")
    return hit


def _truth(value):
    return value if z3.is_bool(value) else value != 0


def _integer(value):
    if z3.is_bool(value):
        return z3.If(value, z3.BitVecVal(1, 2), z3.BitVecVal(0, 2))
    return value


def _align(left, right, extra=0):
    left, right = _integer(left), _integer(right)
    width = max(left.size(), right.size()) + extra
    return z3.SignExt(width - left.size(), left), z3.SignExt(width - right.size(), right)


_BITOPS = {ast.BitAnd: operator.and_, ast.BitOr: operator.or_, ast.BitXor: operator.xor}
_COMPARE = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
            ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}


def _static_int(node):
    """Evaluate constants and index offsets, without executing property code."""
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -_static_int(node.operand)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.LShift)):
        left, right = _static_int(node.left), _static_int(node.right)
        if isinstance(node.op, ast.LShift):
            if not 0 <= right <= 4096:
                raise ValueError("constant shift must be between 0 and 4096")
            return left << right
        return left + right if isinstance(node.op, ast.Add) else left - right
    raise ValueError(f"expected a fixed integer, got {ast.unparse(node)}")


def _expression(node, pins):
    if isinstance(node, ast.Name) and node.id in pins:
        # Native .value is an unsigned Python int. Reserve a sign bit so e.g.
        # ~request and comparisons keep Python's signed, unbounded semantics.
        return z3.ZeroExt(1, pins[node.id])
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        value = int(node.value)
        return z3.BitVecVal(value, value.bit_length() + 1)
    if isinstance(node, ast.UnaryOp):
        value = _expression(node.operand, pins)
        if isinstance(node.op, ast.Not):
            return z3.Not(_truth(value))
        if isinstance(node.op, ast.Invert):
            return ~_integer(value)
        if isinstance(node.op, ast.USub):
            return -z3.SignExt(1, _integer(value))
    if isinstance(node, ast.BinOp):
        left = _expression(node.left, pins)
        op = type(node.op)
        if op is ast.Mod:
            modulus = _static_int(node.right)
            if modulus < 1 or modulus & (modulus - 1):
                raise ValueError("unsigned wrapping requires a positive power-of-two modulus")
            if modulus == 1:
                return z3.BitVecVal(0, 1)
            width = modulus.bit_length() - 1
            value = _integer(left)
            value = z3.SignExt(max(0, width - value.size()), value)
            return z3.ZeroExt(1, z3.Extract(width - 1, 0, value))
        if op in (ast.LShift, ast.RShift):
            shift = _static_int(node.right)
            if not 0 <= shift <= 4096:
                raise ValueError("constant shift must be between 0 and 4096")
            value = _integer(left)
            if op is ast.LShift:
                return z3.SignExt(shift, value) << shift
            return value >> min(shift, value.size() - 1)
        right = _expression(node.right, pins)
        if op in _BITOPS:
            return _BITOPS[op](*_align(left, right))
        if op in (ast.Add, ast.Sub):
            a, b = _align(left, right, extra=1)
            return a + b if op is ast.Add else a - b
    if isinstance(node, ast.IfExp):
        yes, no = _align(_expression(node.body, pins), _expression(node.orelse, pins))
        return z3.If(_truth(_expression(node.test, pins)), yes, no)
    if isinstance(node, ast.Compare) and all(type(op) in _COMPARE for op in node.ops):
        left = _expression(node.left, pins)
        terms = []
        for op, other in zip(node.ops, node.comparators):
            right = _expression(other, pins)
            terms.append(_COMPARE[type(op)](*_align(left, right)))
            left = right
        return z3.And(*terms)
    if isinstance(node, ast.BoolOp):
        value = _expression(node.values[0], pins)
        for operand in node.values[1:]:
            left, right = _align(value, _expression(operand, pins))
            if isinstance(node.op, ast.And):
                value = z3.If(_truth(left), right, left)
            else:
                value = z3.If(_truth(left), left, right)
        return value
    raise ValueError(f"unsupported Python check expression: {ast.unparse(node)}")


class _DutReads(ast.NodeTransformer):
    """Resolve native DUT port reads and simple local aliases in a DUT property."""
    def __init__(self, ports, globals_):
        self.ports = ports
        self.globals = globals_
        self.aliases = {}
        self.bindings = {}
        self.iterations = 0

    def visit_Attribute(self, node):
        if node.attr == "value":
            pin = node.value
            parts = []
            indexed = False
            while isinstance(pin, (ast.Attribute, ast.Subscript)):
                if isinstance(pin, ast.Attribute):
                    parts.append(pin.attr)
                else:
                    index = _static_int(self.visit(pin.slice))
                    if index < 0:
                        raise ValueError("DUT slot indices must be nonnegative")
                    indexed = True
                    parts.append(str(index))
                pin = pin.value
            if parts and isinstance(pin, ast.Name) and pin.id == "dut":
                parts.reverse()
                name = ".".join(parts)
                if indexed:
                    candidates = {name, "_".join(parts)}.intersection(self.ports)
                    if len(candidates) > 1:
                        raise ValueError(f"ambiguous indexed DUT port {name!r}")
                    if candidates:
                        name = candidates.pop()
                if name not in self.ports:
                    raise ValueError(f"unknown DUT port {name!r}")
                key = "dut." + name + ".value"
                self.bindings[key] = name
                return ast.Name(id=key, ctx=ast.Load())
        return self.generic_visit(node)

    def visit_Name(self, node):
        if node.id in self.aliases:
            return self.aliases[node.id]
        value = self.globals.get(node.id)
        if type(value) in (int, bool):
            return ast.Constant(value)
        return node

    def body(self, statements, loops=()):
        normalized = []
        for stmt in statements:
            if isinstance(stmt, ast.For):
                call = stmt.iter
                if (not isinstance(stmt.target, ast.Name) or stmt.orelse
                        or not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name)
                        or call.func.id != "range" or call.keywords or not 1 <= len(call.args) <= 3
                        or "range" in self.globals or "range" in self.aliases):
                    raise ValueError("formal for loops require a fixed built-in range(...)")
                variable = stmt.target.id
                if variable == "dut" or variable in self.globals or variable in dict(loops):
                    raise ValueError(f"invalid formal loop variable {variable!r}")
                bounds = [_static_int(self.visit(copy.deepcopy(arg))) for arg in call.args]
                for index in range(*bounds):
                    self.iterations += 1
                    if self.iterations > 4096:
                        raise ValueError("formal property exceeds 4096 loop iterations")
                    self.aliases[variable] = ast.Constant(index)
                    normalized.extend(self.body(copy.deepcopy(stmt.body), (*loops, (variable, index))))
                continue
            if isinstance(stmt, ast.If):
                # Both branches start from the same locals. A conditional write
                # is a mux when both paths define a value, including a held value.
                stmt.test = self.visit(stmt.test)
                entry = self.aliases.copy()
                stmt.body = self.body(stmt.body, loops)
                yes = self.aliases
                self.aliases = entry
                stmt.orelse = self.body(stmt.orelse, loops)
                no = self.aliases
                self.aliases = {key: yes[key] if yes[key] is no[key] else ast.IfExp(stmt.test, yes[key], no[key])
                                for key in yes.keys() & no.keys()}
                normalized.append(stmt)
                continue
            if loops and isinstance(stmt, (ast.Assert, ast.Expr)):
                stmt.loop_indices = loops
            if not isinstance(stmt, ast.Assign):
                normalized.append(self.visit(stmt))
                continue
            if (len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name)
                    or stmt.targets[0].id in dict(loops)
                    or stmt.targets[0].id == "dut" or stmt.targets[0].id in self.globals):
                raise ValueError("expected a local variable assignment in the formal test")
            expr = self.visit(stmt.value)
            # Validate even an unused assignment: never silently drop a DUT drive
            # or a call to a simulation-side helper.
            dummy = {key: z3.BitVecVal(0, 1) for key in self.bindings}
            _expression(expr, dummy)
            self.aliases[stmt.targets[0].id] = expr
        return normalized


class _SampleReads(ast.NodeTransformer):
    """Render each bound name as a read from a concrete replay sample."""

    def __init__(self, bindings):
        self.bindings = bindings

    def visit(self, node):
        # Local aliases may share subtrees. Keep the proof's tree immutable.
        node = copy.copy(node)
        for name, field in ast.iter_fields(node):
            if isinstance(field, list):
                setattr(node, name, field.copy())
        return super().visit(node)

    def visit_Name(self, node):
        return ast.Subscript(ast.Name("row", ast.Load()),
                             ast.Constant(self.bindings[node.id]), ast.Load())


def edge_checks(fn, ports, *, dut_test=False, eventual_marker=None, sample="across_edge"):
    """Read assert and cover statements without executing a symbolic Python if/assert."""
    if sample not in ("before_edge", "across_edge"):
        raise ValueError(f"unknown sampling mode {sample!r}")
    if not inspect.isfunction(fn) or fn.__code__.co_freevars:
        raise ValueError("pass a Python function whose only inputs are its port arguments")
    lines, start_line = inspect.getsourcelines(fn)
    source_text = textwrap.dedent("".join(lines))
    source = ast.parse(source_text)
    # Keep the author’s spelling before replacing local variables with DUT reads.
    original_asserts = {(n.lineno, n.col_offset): ast.get_source_segment(source_text, n.test)
                        for n in ast.walk(source) if isinstance(n, ast.Assert)}
    if len(source.body) != 1 or not isinstance(source.body[0], ast.FunctionDef):
        raise ValueError("pass a source-backed Python check function")
    definition = source.body[0]
    args = definition.args
    if (definition.decorator_list and not dut_test) or args.defaults or args.kwonlyargs or args.vararg or args.kwarg:
        raise ValueError("use an undecorated check with required positional port arguments")
    names = [arg.arg for arg in definition.args.posonlyargs + definition.args.args]
    if dut_test:
        if names != ["dut"] or inspect.unwrap(fn) is not fn:
            raise ValueError("a DUT property must take a single argument named dut")
        reader = _DutReads(ports, fn.__globals__)
        definition.body = reader.body(definition.body)
        bindings = reader.bindings
    else:
        bindings = {name: name for name in names}
        for name in names:
            if name not in ports:
                raise ValueError(f"{fn.__name__}: no top-level DUT port named {name!r}")

    def predicate(expr, label, kind, guards, statement=None):
        def evaluate(before, after):
            pins = {key: (before if sample == "before_edge" or ports[pin]["direction"] == "input" else after)[pin]
                    for key, pin in bindings.items()}
            condition = _truth(_expression(expr, pins))
            if guards:
                active = z3.And(*[_truth(_expression(test, pins)) == expected for test, expected in guards])
                return z3.Implies(active, condition) if kind == "assert" else z3.And(active, condition)
            return condition
        if statement is not None:
            # Report just the operands of this assertion and its enclosing guards.
            references = {node.id for term in [expr, *(test for test, _ in guards)]
                          for node in ast.walk(term) if isinstance(node, ast.Name)}
            used = {key: pin for key, pin in bindings.items() if key in references}
            evaluate.sample = sample
            evaluate.ports = sorted(set(used.values()))
            evaluate.location = f"{inspect.getsourcefile(fn)}:{start_line + statement.lineno - 1}"
            evaluate.expression = original_asserts[statement.lineno, statement.col_offset]

            # Expand aliases once so a generated replay can check the same branch
            # with concrete samples, independently of the original test module.
            def replay_check():
                body = ast.Assert(expr, None)
                for test, expected in reversed(guards):
                    condition = test if expected else ast.UnaryOp(ast.Not(), test)
                    body = ast.If(condition, [body], [])
                return ast.unparse(_SampleReads(bindings).visit(body))

            evaluate.replay_check = replay_check

            def comparison(row):
                if not (isinstance(expr, ast.Compare) and len(expr.ops) == 1 and isinstance(expr.ops[0], ast.Eq)):
                    return None
                pins = {}
                for key, pin in used.items():
                    phase = "inputs" if ports[pin]["direction"] == "input" else ("before" if sample == "before_edge" else "after")
                    pins[key] = z3.BitVecVal(row[phase][pin], ports[pin]["width"])
                values = []
                for operand in (expr.left, expr.comparators[0]):
                    value = z3.simplify(_integer(_expression(operand, pins)))
                    values.append(value.as_signed_long())
                return tuple(values)

            evaluate.comparison = comparison
        evaluate.__name__ = label
        return evaluate

    checks = []

    def visit(statements, guards):
        for statement in statements:
            if isinstance(statement, ast.If):
                visit(statement.body, guards + [(statement.test, True)])
                visit(statement.orelse, guards + [(statement.test, False)])
                continue
            if isinstance(statement, ast.Assert):
                label = f"{fn.__name__}: {ast.unparse(statement.test)}"
                if statement.msg is not None:
                    if not isinstance(statement.msg, ast.Constant) or not isinstance(statement.msg.value, str):
                        raise ValueError("use a string literal as the assertion message")
                    label = statement.msg.value
                indices = dict(getattr(statement, "loop_indices", ()))
                if indices:
                    if statement.msg is None:
                        label = f"{fn.__name__}: {original_asserts[statement.lineno, statement.col_offset]}"
                    label += " [" + ", ".join(f"{k}={v}" for k, v in indices.items()) + "]"
                check = predicate(statement.test, label, "assert", guards, statement)
                check.loop_indices = indices
                checks.append(("assert", check))
                continue
            if isinstance(statement, ast.Expr):
                call = statement.value
                if statement is definition.body[0] and isinstance(call, ast.Constant) and isinstance(call.value, str):
                    continue
                if (eventual_marker is not None and isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Name) and fn.__globals__.get(call.func.id) is eventual_marker
                        and len(call.args) == 1 and not call.keywords):
                    # The caller checks the response on the entire suffix, independently
                    # of whether the original triggering condition still holds there.
                    checks.append(("trigger", predicate(ast.Constant(True), fn.__name__, "cover", guards)))
                    checks.append(("response", predicate(call.args[0], fn.__name__, "cover", [])))
                    continue
                if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                        and call.func.id not in names and fn.__globals__.get(call.func.id) is cover and len(call.args) == 2
                        and not call.keywords and isinstance(call.args[0], ast.Constant)
                        and isinstance(call.args[0].value, str)):
                    label = call.args[0].value
                    if indices := getattr(statement, "loop_indices", ()):
                        label += " [" + ", ".join(f"{k}={v}" for k, v in indices) + "]"
                    checks.append(("cover", predicate(call.args[1], label, "cover", guards)))
                    continue
            raise ValueError(f"{fn.__name__}: expected assert or cover, got {ast.unparse(statement)}")

    visit(definition.body, [])
    if not checks:
        raise ValueError(f"{fn.__name__}: no assertions or coverage goals")
    return checks
