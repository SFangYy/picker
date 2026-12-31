"""Public builder and Picker CLI tests for property-free uClean DUTs."""

import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
BUILDER = ROOT / "template/formal/export/uclean_export.py"
PICKER = ROOT / "build/bin/picker"
FIXTURES = ROOT / "test/data/formal_m1"


class MissingToolTest(unittest.TestCase):
    def test_reports_how_to_install_optional_export_tools(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            for extension in ("sv", "il"):
                source = root / f"Count.{extension}"
                source.touch()
                command = [
                    sys.executable,
                    BUILDER,
                    "--top",
                    "Count",
                    "--out",
                    root / "out",
                    "--picker-version",
                    "test-picker",
                    source,
                ]
                missing = subprocess.run(
                    command,
                    env={**os.environ, "PATH": str(root)},
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(missing.returncode, 0)
                self.assertIn("Install uClean", missing.stderr)
                self.assertNotIn("Traceback", missing.stderr)
                if shutil.which("uclean"):
                    (root / "uclean").symlink_to(shutil.which("uclean"))
                    missing = subprocess.run(
                        command,
                        env={**os.environ, "PATH": str(root)},
                        text=True,
                        capture_output=True,
                    )
                    (root / "uclean").unlink()
                    self.assertNotEqual(missing.returncode, 0)
                    self.assertIn("Install Yosys", missing.stderr)
                    self.assertNotIn("Traceback", missing.stderr)


@unittest.skipUnless(
    shutil.which("uclean") and shutil.which("yosys"), "requires uclean and Yosys"
)
class ExportBuilderTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.package = self.root / "UT_Count"
        self.source = self.root / "count.sv"
        self.source.write_text("""\
module Count #(parameter WIDTH = 4) (input clock, input reset,
                                    output reg [WIDTH-1:0] count);
  wire [WIDTH-1:0] unobserved = count ^ 1;
  always @(posedge clock)
    if (reset) count <= 0;
    else count <= count + `STEP;
endmodule
""")

    def export(self, *options):
        result = subprocess.run(
            [
                sys.executable,
                BUILDER,
                "--top",
                "Count",
                "--out",
                self.package,
                "--picker-version",
                "test-picker",
                *options,
                self.source,
            ],
            cwd=self.root,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads((self.package / "uclean-export.json").read_text())

    def test_sv_exports_untrimmed_word_model_with_build_overrides(self):
        manifest = self.export(
            "--clock", "clock", "--rtl-param", "WIDTH=7", "--rtl-define", "STEP=3"
        )
        snapshot = self.package / manifest["snapshot"]["path"]
        self.assertTrue(snapshot.is_file())
        source_map = self.package / manifest["source_map"]["path"]
        self.assertIn("count.sv:", source_map.read_text())
        self.assertNotIn(str(self.root), source_map.read_text())
        top = json.loads(source_map.read_text())["modules"]["Count"]
        self.assertEqual(len(top["ports"]["count"]["bits"]), 7)
        self.assertEqual(len(top["netnames"]["unobserved"]["bits"]), 7)
        increment = next(
            cell for cell in top["cells"].values() if cell["type"] == "$add"
        )
        self.assertEqual(increment["connections"]["B"][:4], ["1", "1", "0", "0"])
        model = self.package / manifest["model"]
        native = json.loads((model / "manifest.json").read_text())
        self.assertEqual(native["model_kind"], "word_level")
        self.assertFalse((model / "LeanGoals.lean").exists())

    def test_external_properties_do_not_rebuild_the_design(self):
        # Count HDL reads at the external tool boundary, forwarding all calls
        # to real Yosys (including uClean's RTLIL-to-JSON read).
        log = self.record_yosys_reads()
        options = ("--clock", "clock", "--rtl-define", "STEP=3")
        prop = self.root / "external.sva"
        prop.write_text("first property")
        original = self.export(*options)
        prop.write_text("edited property")
        self.assertEqual(
            self.export(*options)["build_fingerprint"], original["build_fingerprint"]
        )
        self.assertEqual(log.read_text().splitlines(), ["SV"])

    def record_yosys_reads(self):
        tools = self.root / "tools"
        tools.mkdir()
        log = self.root / "yosys-inputs"
        yosys = tools / "yosys"
        yosys.write_text(
            f"#!{sys.executable}\n"
            "import os, pathlib, sys\n"
            f"real = {shutil.which('yosys')!r}\n"
            "args = sys.argv[1:]\n"
            "script = args[args.index('-p') + 1] if '-p' in args else ''\n"
            "for flag in ('-s', '-c'):\n"
            "    if flag in args: script = pathlib.Path(args[args.index(flag) + 1]).read_text()\n"
            "if 'read_verilog' in script:\n"
            f"    with open({str(log)!r}, 'a') as stream: stream.write('SV\\n')\n"
            "os.execv(real, [real, *args])\n"
        )
        yosys.chmod(0o755)
        self.enterContext(
            patch.dict(os.environ, PATH=f"{tools}{os.pathsep}{os.environ['PATH']}")
        )
        return log

    def test_changes_to_rtl_build_inputs_invalidate_cached_elaboration(self):
        log = self.record_yosys_reads()
        header = self.root / "step.vh"
        header.write_text("`define EXTRA 1\n")
        self.source.write_text(
            '`include "step.vh"\n'
            + self.source.read_text().replace("+ `STEP", "+ `STEP + `EXTRA")
        )
        keys = [self.export("--rtl-define", "STEP=3")["build_fingerprint"]]
        options = ["--rtl-define", "STEP=2"]
        keys.append(self.export(*options)["build_fingerprint"])
        options.extend(["--rtl-param", "WIDTH=7"])
        keys.append(self.export(*options)["build_fingerprint"])
        options.extend(["--clock", "clock"])
        keys.append(self.export(*options)["build_fingerprint"])
        self.source.write_text(self.source.read_text() + "\n// design edit\n")
        keys.append(self.export(*options)["build_fingerprint"])
        header.write_text("`define EXTRA 2\n")
        keys.append(self.export(*options)["build_fingerprint"])
        self.assertEqual(len(set(keys)), 6)
        self.assertEqual(log.read_text().splitlines(), ["SV"] * 6)

    def test_rtlil_reuses_snapshot_bytes_and_supplied_source_map(self):
        sv = self.export("--clock", "clock", "--rtl-define", "STEP=3")
        rtlil = (self.package / sv["snapshot"]["path"]).read_bytes()
        self.source = self.root / "count.rtlil"
        self.source.write_bytes(rtlil)
        source_map = self.root / "count.sources.json"
        source_map.write_text('{"count": "rtl/counter.sv:42"}\n')
        self.package = self.root / "from_snapshot"
        built = self.export("--clock", "clock", "--source-map", str(source_map))
        self.assertEqual((self.package / built["snapshot"]["path"]).read_bytes(), rtlil)
        self.assertEqual(built["snapshot"]["sha256"], hashlib.sha256(rtlil).hexdigest())
        self.assertEqual(
            (self.package / built["source_map"]["path"]).read_bytes(),
            source_map.read_bytes(),
        )

    def test_firrtl_export_does_not_require_yosys(self):
        self.source = self.root / "count_good.fir"
        self.source.write_text(
            (FIXTURES / self.source.name)
            .read_text()
            .replace("count <= value", "count <= value @[rtl/counter.scala 23:7]")
        )
        tools = self.root / "tools"
        tools.mkdir()
        (tools / "uclean").symlink_to(shutil.which("uclean"))
        with patch.dict(os.environ, PATH=str(tools)):
            manifest = self.export("--top", "count_good", "--clock", "clk")
        snapshot = self.package / manifest["snapshot"]["path"]
        self.assertEqual(snapshot.read_bytes(), self.source.read_bytes())
        self.assertEqual(
            manifest["snapshot"]["sha256"],
            hashlib.sha256(self.source.read_bytes()).hexdigest(),
        )
        model = json.loads(
            (self.package / manifest["model"] / "manifest.json").read_text()
        )
        self.assertEqual(model["properties"], [])
        self.assertIsNone(manifest["build"]["tools"]["yosys"])
        source_map = json.loads(
            (self.package / manifest["source_map"]["path"]).read_text()
        )
        self.assertIn("rtl/counter.scala 23:7", source_map["locations"].values())


@unittest.skipUnless(PICKER.is_file(), "requires built Picker")
class ExportCLITest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.output = self.root / "exported"

    def export(self, source, *options, env=None):
        result = subprocess.run(
            [
                PICKER,
                "export",
                source,
                "--sdir",
                ROOT / "template",
                "--tdir",
                self.output,
                *options,
            ],
            cwd=self.root,
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def import_package(self, code, *, env=None):
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); " + code,
                self.output,
            ],
            cwd=self.root,
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("uclean"), "requires uclean")
    def test_firrtl_export_imports_without_simulator_or_optional_python_modules(self):
        self.export(
            FIXTURES / "count_good.fir",
            "--formal-backend",
            "uclean",
        )
        self.import_package("""
from UT_count_good import uclean_package as dut
assert dut.model_path.joinpath('model.ir.json').is_file()
assert dut.snapshot_path.suffix == '.fir'
assert dut.source_map_path.is_file()
assert len(dut.build_fingerprint) == 64
assert dut.metadata['clock'] == 'clk'
assert not {'uclean', 'pytest', 'ucagent'} & sys.modules.keys()
try:
    dut.require_uclean()
except ImportError as error:
    assert 'Install the uClean Python package' in str(error)
else:
    raise AssertionError('uClean should not be installed in isolated Python')
""")

    @unittest.skipUnless(
        shutil.which("yosys") and shutil.which("uclean"), "requires Yosys and uclean"
    )
    def test_rtlil_cli_preserves_the_snapshot_and_imports_without_verilator(self):
        source = self.root / "count_good.sv"
        shutil.copyfile(FIXTURES / source.name, source)
        snapshot = self.root / "count_good.il"
        subprocess.run(
            [
                "yosys",
                "-Qq",
                "-p",
                "read_verilog -sv count_good.sv; hierarchy -top count_good; write_rtlil count_good.il",
            ],
            cwd=self.root,
            check=True,
        )
        source_map = self.root / "source-map.json"
        source_map.write_text('{"count": "count_good.sv:5"}\n')
        self.export(snapshot, "--formal-backend", "uclean")
        self.import_package("""
from pathlib import Path
from UT_count_good import uclean_package as formal
assert formal.model_path.joinpath('model.ir.json').is_file()
assert formal.snapshot_path.read_bytes() == Path('count_good.il').read_bytes()
assert formal.source_map_path.read_bytes() == Path('source-map.json').read_bytes()
assert not {'uclean', 'pytest', 'ucagent'} & sys.modules.keys()
""")

    @unittest.skipUnless(
        shutil.which("verilator") and shutil.which("yosys"),
        "requires Verilator and Yosys",
    )
    def test_yosys_formal_still_exports_the_smt_model_and_formalmc_adapter(self):
        self.export(FIXTURES / "count_good.sv", "--formal", "--build-threads", "2")
        self.assertTrue((self.output / "model.smt2").is_file())
        self.assertTrue((self.output / "mc_native.py").is_file())
        metadata = json.loads((self.output / "formal-model.json").read_text())
        self.assertEqual(metadata["clock"], "clk")
        self.assertFalse((self.output / "uclean_package.py").exists())

    @unittest.skipUnless(shutil.which("verilator"), "requires Verilator")
    def test_simulation_only_adder_runs_without_rust_lean_or_uclean(self):
        tools = self.root / "tools"
        tools.mkdir()
        # The HDL suite's Verilator launcher finds its installation via its
        # own path. Use a forwarding executable so the rest of that suite
        # doesn't need to be exposed to the export or the Python runtime.
        verilator = tools / "verilator"
        verilator.write_text(
            f'#!/bin/sh\nexec {shlex.quote(shutil.which("verilator"))} "$@"\n'
        )
        verilator.chmod(0o755)
        env = {**os.environ, "PATH": os.pathsep.join((str(tools), "/usr/bin", "/bin"))}
        for name in ("rustc", "cargo", "lean", "lake", "uclean"):
            self.assertIsNone(shutil.which(name, path=env["PATH"]))
        self.export(
            ROOT / "example/Adder/Adder.v",
            "--sname",
            "Adder",
            "--build-threads",
            "2",
            env=env,
        )
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-c",
                """
import sys
sys.path.insert(0, sys.argv[1])
from exported import DUTAdder
dut = DUTAdder()
try:
    dut.a.value, dut.b.value, dut.cin.value = 1, 2, 0
    dut.Step(1)
    assert dut.sum.value == 3
finally:
    dut.Finish()
""",
                self.root,
            ],
            cwd=self.root,
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(
        shutil.which("verilator") and shutil.which("yosys"),
        "requires Verilator and Yosys",
    )
    def test_sv_packages_verilator_and_uclean_with_the_same_parameter_override(self):
        if not shutil.which("uclean"):
            self.skipTest("requires uclean")
        source = self.root / "Count.sv"
        source.write_text("""\
`include "constants.vh"
module Count #(parameter WIDTH = 4) (input clk, input reset,
                                    output reg [WIDTH-1:0] count);
  always @(posedge clk)
    if (reset) count <= 0;
    else count <= count + WIDTH'(`STEP + `EXTRA);
endmodule
""")
        include = self.root / "headers"
        include.mkdir()
        (include / "constants.vh").write_text("`define EXTRA 1\n")
        filelist = self.root / "inputs.f"
        filelist.write_text("+incdir+headers\n+define+STEP=6\n")
        options = (
            "--formal-backend",
            "uclean",
            "--rtl-param",
            "WIDTH=2+5",
            "--rtl-define",
            "STEP=3",
            "--filelist",
            filelist,
            "--build-threads",
            "2",
        )
        self.export(source, *options)
        self.import_package("""
from UT_Count import DUTCount, uclean_package as formal
import json
counts = json.loads(formal.source_map_path.read_text())['modules']['Count']['ports']['count']['bits']
assert len(counts) == 7
dut = DUTCount()
try:
    assert dut.count.W() == 7
    dut.InitClock('clk')
    dut.reset.AsImmWrite()
    dut.reset.value = 1
    dut.Step(1)
    dut.reset.value = 0
    dut.Step(1)
    assert dut.count.value == 4
finally:
    dut.Finish()
assert formal.model_path.joinpath('model.ir.json').is_file()
assert not {'uclean', 'pytest', 'ucagent'} & sys.modules.keys()
""")
        manifest = self.output / "UT_Count/uclean-export.json"
        first = manifest.read_bytes()
        snapshot = manifest.parent / json.loads(first)["snapshot"]["path"]
        elaborated = snapshot.stat().st_mtime_ns
        (self.root / "external.sva").write_text("edited external property")
        self.export(source, *options)
        self.assertEqual(manifest.read_bytes(), first)
        self.assertEqual(snapshot.stat().st_mtime_ns, elaborated)
