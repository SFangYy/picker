"""Run a Picker edge predicate as a clocked SVA property on registered outputs."""
import json
import re
import shutil
import subprocess

import z3


_BINARY = {
    "and": "&&", "or": "||", "=": "==", "distinct": "!=", "bvand": "&", "bvor": "|",
    "bvxor": "^", "bvadd": "+", "bvsub": "-",
}
_SIGNED = {"bvslt": "<", "bvsle": "<=", "bvsgt": ">", "bvsge": ">="}


def expression_sv(expr, pins, lines, memo):
    """Name every intermediate at its Z3 width to preserve Python integer semantics."""
    key = expr.get_id()
    if key in memo:
        return memo[key]
    if key in pins:
        return pins[key]
    width = 1 if z3.is_bool(expr) else expr.size()
    if z3.is_bv_value(expr):
        return f"{width}'d{expr.as_long()}"
    if z3.is_true(expr) or z3.is_false(expr):
        return "1'b1" if z3.is_true(expr) else "1'b0"
    args = [expression_sv(arg, pins, lines, memo) for arg in expr.children()]
    op = str(expr.decl().name())
    if op == "=>":
        rhs = f"!{args[0]} || {args[1]}"
    elif op in _BINARY:
        rhs = f" {_BINARY[op]} ".join(args)
    elif op in _SIGNED:
        rhs = f"$signed({args[0]}) {_SIGNED[op]} $signed({args[1]})"
    elif op in ("zero_extend", "sign_extend"):
        rhs = args[0] if op == "zero_extend" else f"$signed({args[0]})"
    elif op in ("not", "bvnot", "bvneg"):
        rhs = {"not": "!", "bvnot": "~", "bvneg": "-"}[op] + args[0]
    elif op == "if":
        rhs = f"{args[0]} ? {args[1]} : {args[2]}"
    else:
        raise ValueError(f"unsupported SVA lowering of {op}")
    wire = f"expr_{len(memo)}"
    lines.append(f"  wire [{width-1}:0] {wire} = {rhs};")
    memo[key] = wire
    return wire


def write_checker(package, folder, design, reset, depth, kind, predicate):
    debug = package / "formal-debug"
    top = design["top"]
    module = json.loads((debug / "design.json").read_text())["modules"][top]
    if design["reset_idle"]:
        raise ValueError("the Python-to-SVA adapter currently requires synchronous registers")
    if any("init" in net["attributes"] for net in module["netnames"].values()):
        raise ValueError("DUT register initializers need an engine-specific initialization mapping")
    registered = {bit for cell in module["cells"].values() if cell["type"] == "$dff"
                  for bit in cell["connections"]["Q"]}
    ports = design["ports"]
    symbols = {n: z3.BitVec(n, p["width"]) for n, p in ports.items()}
    expr = predicate(symbols, symbols)
    used = {str(v.decl().name()) for v in z3.z3util.get_vars(expr)}
    inputs = ["input wire check_clk"]
    connections = [f".{design['clock']}(check_clk)"]
    lines = []
    leaves = {}
    for name, port in ports.items():
        width = port["width"]
        wire = f"pin_{name}"
        decl = f"wire [{width-1}:0] {wire}"
        if port["direction"] == "input":
            inputs.append(f"input {decl}")
            if name in used:
                lines += [f"  reg [{width-1}:0] sampled_{name};", f"  always @(posedge check_clk) sampled_{name} <= {wire};"]
            leaves[symbols[name].get_id()] = f"sampled_{name}"
        elif name in used:
            if not all(bit in registered or bit in ("0", "1") for bit in module["ports"][name]["bits"]):
                raise ValueError(f"formal output {name} must be registered to align its post-edge value")
            lines.append(f"  {decl};")
            leaves[symbols[name].get_id()] = wire
        else:
            continue
        connections.append(f".{name}({wire})")
    lines.append(f"  {top} dut({', '.join(connections)});")
    # SVA samples before NBA updates. At sample N+1, a direct flop output
    # still holds its value after edge N and sampled inputs belong to edge N.
    count_width = (depth + 1).bit_length() if kind == "cover" else 1
    terminal_count = depth + 1 if kind == "cover" else 1
    lines += [f"  reg [{count_width-1}:0] age = 0;",
              f"  always @(posedge check_clk) if (age < {terminal_count}) age <= age + 1'b1;"]
    if reset:
        lines.append(f"  initial_reset: assume property (@(posedge check_clk) age != 0 || pin_{reset[0]} == 1'b{reset[1]});")
    condition = expression_sv(expr, leaves, lines, {})
    goal = f"(age == 0 || {condition})" if kind == "assert" else f"(age != 0 && age <= {depth} && {condition})"
    lines.append(f"  picker_goal: {kind} property (@(posedge check_clk) {goal});")
    folder.mkdir()
    shutil.copyfile(debug / "design.sv", folder / "design.sv")
    (folder / "checker.sv").write_text("module picker_formal_top(" + ", ".join(inputs) + ");\n"
                                       + "\n".join(lines) + "\nendmodule\n")
    (folder / "files.f").write_text("design.sv\nchecker.sv\n")


def run_job(folder, executable, kind):
    """Only accept a completed summary row for our named goal."""
    (folder / "run.tcl").write_text(
        "read_design -top picker_formal_top -sysv -mfcu {design.sv checker.sv}\n"
        "def_clk check_clk\nset_opt -auto_reset off\nadd_init age -zero\n"
        "set_opt -time 60\nprove\nshow_prop -summary\nexit\n"
    )
    log = folder / "formalmc.log"
    with log.open("w") as output:
        proc = subprocess.run([executable, "-f", "run.tcl", "-override", "-work_dir", "work"],
                              cwd=folder, stdout=output, stderr=subprocess.STDOUT)
    # Remote launchers may truncate their console stream. FormalMC writes the
    # complete property table in its own job log even in that case.
    native_log = folder / "work" / "avis.log"
    report = (native_log if native_log.is_file() else log).read_text(errors="replace")
    rows = re.findall(r"^\s*\d+\s+(?:\S+\.)?picker_goal\s*:\s*(\w+)", report, re.MULTILINE)
    if proc.returncode or len(rows) != 1 or re.search(r"^\s*Error(?:-|:)", report, re.MULTILINE):
        raise RuntimeError(f"FormalMC exit {proc.returncode}, expected one picker_goal summary: {log}")
    if rows[0] == "Pass":
        return "proved" if kind == "assert" else "covered"
    if rows[0] == "Fail":
        return "fail" if kind == "assert" else "unreached"
    return "unknown"
