"""Build the opt-in formal companion from Picker's simulator file list."""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile


def describe(module):
    ports = module["ports"]
    clocks = set()
    scalar_inputs = {p["bits"][0]: name for name, p in ports.items()
                     if p["direction"] == "input" and len(p["bits"]) == 1}
    reset_idle = {}
    for cell in module["cells"].values():
        kind = cell["type"]
        if kind in {"$dff", "$adff", "$adffe"}:
            if int(cell["parameters"]["CLK_POLARITY"], 2) != 1:
                raise ValueError("formal requires positive-edge registers")
            clocks.update(cell["connections"]["CLK"])
            if "ARST" in cell["connections"]:
                reset = scalar_inputs.get(cell["connections"]["ARST"][0])
                if reset is None:
                    raise ValueError("async reset replay requires a scalar top-level reset input")
                inactive = 1 - int(cell["parameters"]["ARST_POLARITY"], 2)
                if reset_idle.setdefault(reset, inactive) != inactive:
                    raise ValueError(f"conflicting async reset polarities on {reset}")
        elif kind == "$mem_v2":
            # clk2fflogic lowers enabled memory clocks. Asynchronous read ports have
            # no active clock; synchronous ports must use the same rising edge as the DUT.
            for prefix in ("RD", "WR"):
                enabled = int(cell["parameters"][prefix + "_CLK_ENABLE"], 2)
                positive = int(cell["parameters"][prefix + "_CLK_POLARITY"], 2)
                bits = cell["connections"][prefix + "_CLK"]
                if enabled & ~positive or (prefix == "WR" and enabled != (1 << len(bits)) - 1):
                    raise ValueError("formal memories require positive-edge writes and positive-edge or async reads")
                clocks.update(bit for i, bit in enumerate(bits) if enabled & (1 << i))
        elif kind not in {
            "$not", "$pos", "$neg", "$and", "$or", "$xor", "$xnor", "$reduce_and",
            "$reduce_or", "$reduce_xor", "$reduce_xnor", "$reduce_bool", "$shl",
            "$shr", "$sshl", "$sshr", "$shift", "$shiftx", "$lt", "$le", "$eq",
            "$ne", "$ge", "$gt", "$add", "$sub", "$mul", "$div", "$mod",
            "$logic_not", "$logic_and", "$logic_or", "$mux", "$pmux", "$bmux",
            "$bwmux", "$bweqx", "$eqx", "$nex", "$slice", "$concat", "$scopeinfo",
        }:
            raise ValueError(f"unsupported formal cell {kind} at {cell['attributes'].get('src')}")
    candidates = [name for name, port in ports.items()
                  if port["direction"] == "input" and len(port["bits"]) == 1
                  and set(port["bits"]) == clocks]
    if len(clocks) != 1 or len(candidates) != 1:
        raise ValueError("formal requires one scalar top-level clock driving all registers")
    clock = candidates[0]
    for name, port in ports.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or port["direction"] not in ("input", "output"):
            raise ValueError(f"unsupported formal port {name}")
        if name != clock and clocks.intersection(port["bits"]):
            raise ValueError("formal does not support observing the clock as data")
    for cell in module["cells"].values():
        for pin, bits in cell["connections"].items():
            clock_pins = {"RD_CLK", "WR_CLK"} if cell["type"] == "$mem_v2" else {"CLK"}
            if clocks.intersection(bits) and pin not in clock_pins:
                raise ValueError("formal does not support using the clock as data")
    return {"clock": clock, "reset_idle": reset_idle, "ports": {name: {"direction": p["direction"], "width": len(p["bits"])}
            for name, p in ports.items() if name != clock}}


def build(top, target, *, sva=False, clock=None):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", top):
        raise ValueError("formal requires a simple top-level module name")
    yosys = shutil.which("yosys") or shutil.which("yowasp-yosys")
    if not yosys and not sva:
        raise SystemExit("install yosys or yowasp-yosys to use picker export --formal")
    with tempfile.TemporaryDirectory(dir=".") as work:
        work = Path(work)
        with (work / "design.sv").open("wb") as source:
            subprocess.run(["verilator", "-E", "-P", "--top-module", top,
                            *shlex.split(os.environ.get("SIMULATOR_FLAGS", "")),
                            "-f", "filelist.f"], stdout=source, check=True)
        if sva:
            out = target / "sva"
            out.mkdir(exist_ok=True)
            shutil.copyfile(work / "design.sv", out / "design.sv")
            recipe = Path(__file__).with_name("properties.sby").read_text()
            (out / "properties.sby").write_text(recipe.replace("@TOP@", top))
            return
        script = (f"read_verilog -sv design.sv; hierarchy -check -top {top}; "
                  f"prep -flatten -top {top}; check -assert; write_json design.json")
        subprocess.run([yosys, "-Qq", "-p", script], cwd=work, check=True)
        module = json.loads((work / "design.json").read_text())["modules"][top]
        try:
            metadata = describe(module)
            if clock and metadata["clock"] != clock:
                raise ValueError(f"expected clock {clock}, found {metadata['clock']}")
        except ValueError as error:
            raise SystemExit(f"picker --formal: unsupported RTL in {top}: {error}") from None
        subprocess.run([yosys, "-Qq", "-p", "read_json design.json; clk2fflogic; write_smt2 -wires model.smt2"],
                       cwd=work, check=True)
        # Preserve the exact Yosys input and its corresponding cell/source map.
        # Backends and failure reports use these alongside the symbolic model.
        debug = target / "formal-debug"
        debug.mkdir(exist_ok=True)
        for filename in ("design.json", "design.sv"):
            shutil.copyfile(work / filename, debug / filename)
        metadata["top"] = top
        shutil.copyfile(work / "model.smt2", target / "model.smt2")
        (target / "formal-model.json").write_text(json.dumps(metadata, indent=2) + "\n")


if __name__ == "__main__":
    clock = next((arg.removeprefix("--clock=") for arg in sys.argv[3:] if arg.startswith("--clock=")), None)
    build(sys.argv[1], Path(sys.argv[2]), sva="--sva" in sys.argv[3:], clock=clock)
