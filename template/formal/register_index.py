"""Build guarded write sites for a flat, single-clock always_ff module."""


def expression(node):
    kind = node.kind.name
    width = node.type.bitWidth
    if kind == "NamedValue":
        return dict(op="pin", name=node.symbol.name, width=width)
    if kind == "IntegerLiteral":
        return dict(op="literal", value=int(node.value), width=width)
    if kind == "Conversion":
        if node.operand.type.isSigned and node.operand.type.bitWidth < width:
            raise ValueError("signed extension")
        return dict(op="width", args=[expression(node.operand)], width=width)
    if kind == "UnaryOp" and node.op.name in ("LogicalNot", "BitwiseNot"):
        return dict(op=node.op.name, args=[expression(node.operand)], width=width)
    if kind == "BinaryOp" and node.op.name in (
            "LogicalAnd", "LogicalOr", "BinaryXor", "BinaryAnd", "BinaryOr", "Add", "Subtract", "Equality"):
        return dict(op=node.op.name, args=[expression(node.left), expression(node.right)], width=width)
    raise ValueError(f"unsupported expression {kind}")


def write_sites(stmt, guards, clock, line):
    kind = stmt.kind.name
    if kind == "Block" and stmt.blockKind.name == "Sequential":
        yield from write_sites(stmt.body, guards, clock, line)
    elif kind == "List":
        for child in stmt.list:
            yield from write_sites(child, guards, clock, line)
    elif kind == "Conditional" and len(stmt.conditions) == 1 and stmt.conditions[0].pattern is None:
        cond = stmt.conditions[0].expr
        guard = dict(text=str(cond.syntax).strip(), expr=expression(cond))
        for branch, take in [(stmt.ifTrue, True), (stmt.ifFalse, False)]:
            if branch is not None:
                yield from write_sites(branch, [*guards, dict(guard, take=take)], clock, line)
    elif kind == "ExpressionStatement" and stmt.expr.kind.name == "Assignment":
        a = stmt.expr
        if not a.isNonBlocking or a.left.kind.name != "NamedValue" or a.timingControl is not None:
            raise ValueError("requires whole-register nonblocking assignments without delays")
        yield dict(register=a.left.symbol.name, clock=clock, guards=guards, rhs=expression(a.right),
                   statement=str(a.syntax).strip(), line=line(a.sourceRange.start))
    else:
        raise ValueError(f"unsupported statement {kind}")


def sequential_index(body, line):
    regs = {}
    clocks = set()
    try:
        for member in body:
            if member.kind.name in ("GenerateBlock", "GenerateBlockArray", "Instance", "InstanceArray"):
                raise ValueError("requires a flat module")
            if member.kind.name != "ProceduralBlock":
                continue
            if member.procedureKind.name != "AlwaysFF" or member.body.kind.name != "Timed":
                raise ValueError("requires always_ff with a single posedge")
            event = member.body.timing
            if (event.kind.name != "SignalEvent" or event.edge.name != "PosEdge" or
                    event.expr.kind.name != "NamedValue" or event.iffCondition is not None):
                raise ValueError("unsupported clocking event")
            clock = event.expr.symbol.name
            clocks.add(clock)
            local = {}
            for site in write_sites(member.body.stmt, [], clock, line):
                local.setdefault(site["register"], []).append(site)
            if regs.keys() & local.keys() or len(clocks) != 1:
                raise ValueError("multiple writer processes or clocks")
            regs.update(local)
    except (ValueError, TypeError) as exc:
        return dict(unresolved=str(exc))
    return dict(registers=regs)


def build_index(path, top):
    from pyslang.ast import Compilation
    from pyslang.syntax import SyntaxTree

    tree = SyntaxTree.fromFile(str(path))
    comp = Compilation()
    comp.addSyntaxTree(tree)
    roots = [t for t in comp.getRoot().topInstances if t.name == top]
    if len(roots) != 1 or any(d.isError() for d in comp.getAllDiagnostics()):
        raise ValueError("cannot elaborate the exported RTL snapshot")
    body = roots[0].body
    line = tree.sourceManager.getLineNumber
    seq = sequential_index(body, line)
    if "unresolved" in seq:
        raise ValueError(seq["unresolved"])
    aliases = {}
    inputs = set()
    for member in body:
        if member.kind.name == "Port" and member.direction.name == "In":
            inputs.add(member.name)
        if member.kind.name == "ContinuousAssign":
            a = member.assignment
            if (a.left.kind.name == a.right.kind.name == "NamedValue"
                    and a.left.type.bitWidth == a.right.type.bitWidth):
                aliases[a.left.symbol.name] = (a.right.symbol.name, line(a.sourceRange.start))
    return seq["registers"], aliases, inputs
