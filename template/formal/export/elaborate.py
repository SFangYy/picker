"""Freeze the flattened design before selecting any formal observation outputs."""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess


def elaborate(top, files, output):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", top):
        raise ValueError("Expected a simple RTL top")
    if not files or any(not re.fullmatch(r"[\w./-]+", name) or Path(name).is_absolute()
                        or ".." in Path(name).parts for name in files):
        raise ValueError("Expected relative RTL source paths")
    yosys = shutil.which("yosys") or shutil.which("yowasp-yosys")
    if not yosys:
        raise ValueError("Install Yosys to elaborate formal RTL")
    # Relative source paths preserve original source locations in all projections.
    steps = [*(f'read_verilog -sv -defer "{name}"' for name in files),
             f"hierarchy -check -top {top}", "proc", "flatten", "write_rtlil shared.il"]
    subprocess.run([yosys, "-Q", "-p", "; ".join(steps)], check=True)
    Path("shared.il").replace(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("top")
    parser.add_argument("files", type=json.loads)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    elaborate(args.top, args.files, args.output)
