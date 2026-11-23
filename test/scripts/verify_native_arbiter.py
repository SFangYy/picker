"""Export and prove the UCAgent arbiter at two widths using the existing pytest."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEST = ROOT / "example/UCAgentPython/arbiter/test_formal.py"


def replace_once(src, text, replacement):
    if src.count(text) != 1:
        raise ValueError(f"Expected one {text!r} in the arbiter fixture")
    return src.replace(text, replacement)


def counterexample(path, width):
    names, events = {}, {}
    for line in path.read_text().splitlines():
        if line.startswith("$var "):
            _, _, _, code, name, _ = line.split()
            names[name.split("[")[0]] = code
        elif line.startswith("#"):
            when = int(line[1:])
            delta = events.setdefault(when, {})
        elif line.startswith("b"):
            bits, code = line[1:].split()
            delta[code] = bits
        elif line[:1] in ("0", "1", "x", "z"):
            delta[line[1:]] = line[0]
    previous, state = None, {}
    for when, delta in events.items():
        if state.get(names["clk"]) == "0" and delta.get(names["clk"]) == "1":
            grant = int(state[names["grant"]], 2)
            if previous and grant & ~previous[1]:
                return {
                    "request_time": previous[0],
                    "request": f"{previous[1]:0{width}b}",
                    "grant_time": when,
                    "grant": f"{grant:0{width}b}",
                }
            previous = when, int(state[names["request"]], 2)
        state.update(delta)
    raise ValueError(f"No adjacent rising edges violate the Python assertion in {path}")


def run_case(out, source, width, broken, launcher):
    variant = ("fault" if broken else "good") + str(width)
    case = out / variant
    case.mkdir()
    for module in ("arbiter", "gnt2bin"):
        src = (source / f"{module}.v").read_text()
        src = replace_once(src, "NUM_PORTS = 6", f"NUM_PORTS = {width}")
        if broken and module == "arbiter":
            src = replace_once(
                src,
                "grant <= token & request;",
                "grant <= request == (1 << (NUM_PORTS-1)) ? 'd1 : (token & request);",
            )
        (case / f"{module}.v").write_text(src)
    with (case / "picker.log").open("w") as log:
        subprocess.run(
            [
                ROOT / "build/bin/picker",
                "export",
                case / "arbiter.v",
                case / "gnt2bin.v",
                "--sname",
                "arbiter",
                "--formal",
                "--tdir",
                case / "arbiter",
            ],
            cwd=ROOT,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=True,
        )
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join([str(case), str(ROOT / "integrations/pytest"), os.environ.get("PYTHONPATH", "")]),
    )
    with (case / "pytest.log").open("w") as log:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                f"{TEST}::test_grant_requires_request",
                "--picker-formal-backend=formalmc-vdb",
                f"--picker-formalmc-exec={launcher}",
                f"--basetemp={case / 'pytest'}",
            ],
            cwd=ROOT,
            check=False,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    jobs = [
        p
        for p in (case / "pytest").glob("*/formalmc-vdb-1")
        if not p.parent.is_symlink()
    ]
    if len(jobs) != 1 or result.returncode != int(broken):
        raise RuntimeError(
            f"{variant}: unexpected pytest result, see {case / 'pytest.log'}"
        )
    job = jobs[0]
    binding = json.loads((job / "binding.json").read_text())
    if (
        set(map(len, binding["ports_lsb_first"].values())) != {width}
        or binding["native_cells"]["dff"] != width
    ):
        raise ValueError(f"Wrong bindings in {job}")
    expected = "Fail" if broken else "Pass"
    report = (job / "work/avis.log").read_text()
    if not re.search(
        r"^\s*1\s+picker_goal\s*:\s*" + expected + r"\b", report, re.MULTILINE
    ):
        raise RuntimeError(f"Missing native {expected} in {job}")
    row = {
        "variant": variant,
        "status": expected,
        "property": binding["assertion"],
        "job": str(job),
    }
    row["backend_sha256"] = {
        name: hashlib.sha256((case / "arbiter" / name).read_bytes()).hexdigest()
        for name in ("mc_native.py", "mc_vdb.py", "python_checks.py")
    }
    if (job / "checker.sv").exists() or "read_design -format vdb" not in (job / "run.tcl").read_text():
        raise RuntimeError(f"Expected native VDB submission in {job}")
    if broken:
        row["counterexample"] = counterexample(
            job / "work/avis/picker_goal/picker_goal.vcd", width
        )
    print(json.dumps(row), flush=True)
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--rtl-dir", type=Path, default=ROOT.parent / "UCAgent/examples/Formal/arbiter"
    )
    parser.add_argument(
        "--exec", default="FormalMC", help="FormalMC executable or launcher"
    )
    parser.add_argument(
        "--out", type=Path, help="new directory for packages and evidence"
    )
    args = parser.parse_args()
    if args.out:
        out = args.out.resolve()
        out.mkdir(parents=True)
    else:
        out = Path(tempfile.mkdtemp(prefix="picker-native-arbiter-"))
    print(out, flush=True)
    rows = [
        run_case(out, args.rtl_dir, width, broken, args.exec)
        for width in (6, 8)
        for broken in (False, True)
    ]
    if any(row["backend_sha256"] != rows[0]["backend_sha256"] for row in rows):
        raise RuntimeError("Exported packages used different native backend versions")
    (out / "results.json").write_text(json.dumps(rows, indent=2) + "\n")
