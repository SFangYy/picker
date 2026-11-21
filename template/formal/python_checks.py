"""Translate side-effect-free checks from a Python helper into edge predicates."""
import ast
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
        right = _expression(node.right, pins)
        op = type(node.op)
        if op in _BITOPS:
            return _BITOPS[op](*_align(left, right))
        if op in (ast.Add, ast.Sub):
            a, b = _align(left, right, extra=1)
            return a + b if op is ast.Add else a - b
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


def edge_checks(fn, ports):
    """Read assert and cover statements without executing a symbolic Python if/assert."""
    if not inspect.isfunction(fn) or fn.__code__.co_freevars:
        raise ValueError("pass a Python function whose only inputs are its port arguments")
    source = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    if len(source.body) != 1 or not isinstance(source.body[0], ast.FunctionDef):
        raise ValueError("pass a source-backed Python check function")
    definition = source.body[0]
    args = definition.args
    if definition.decorator_list or args.defaults or args.kwonlyargs or args.vararg or args.kwarg:
        raise ValueError("use an undecorated check with required positional port arguments")
    names = [arg.arg for arg in definition.args.posonlyargs + definition.args.args]
    for name in names:
        if name not in ports:
            raise ValueError(f"{fn.__name__}: no top-level DUT port named {name!r}")

    def predicate(expr, label, kind, guards):
        def evaluate(before, after):
            pins = {name: (before if ports[name]["direction"] == "input" else after)[name] for name in names}
            condition = _truth(_expression(expr, pins))
            if guards:
                active = z3.And(*[_truth(_expression(test, pins)) == expected for test, expected in guards])
                return z3.Implies(active, condition) if kind == "assert" else z3.And(active, condition)
            return condition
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
                checks.append(("assert", predicate(statement.test, label, "assert", guards)))
                continue
            if isinstance(statement, ast.Expr):
                call = statement.value
                if statement is definition.body[0] and isinstance(call, ast.Constant) and isinstance(call.value, str):
                    continue
                if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                        and call.func.id not in names and fn.__globals__.get(call.func.id) is cover and len(call.args) == 2
                        and not call.keywords and isinstance(call.args[0], ast.Constant)
                        and isinstance(call.args[0].value, str)):
                    checks.append(("cover", predicate(call.args[1], call.args[0].value, "cover", guards)))
                    continue
            raise ValueError(f"{fn.__name__}: expected assert or cover, got {ast.unparse(statement)}")

    visit(definition.body, [])
    if not checks:
        raise ValueError(f"{fn.__name__}: no assertions or coverage goals")
    return checks
