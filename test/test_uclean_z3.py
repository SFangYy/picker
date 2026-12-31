import importlib.util
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from template.formal import property_ir

if all(importlib.util.find_spec(lib) for lib in ("z3", "uclean")):
    from template.formal import uclean_z3

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "test/data/formal_m1"


def count_step(dut):
    expected = dut.count
    if dut.reset:
        expected = 0
    elif dut.en:
        expected = (expected + 1) % 256
    assert after(dut.count) == expected


@unittest.skipUnless(
    all(shutil.which(tool) for tool in ("picker", "uclean"))
    and all(importlib.util.find_spec(lib) for lib in ("z3", "uclean")),
    "requires picker, uclean and z3",
)
class VerificationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workspace = Path(cls.enterClassContext(TemporaryDirectory()))

    def export(self, source):
        source = Path(source)
        output = self.workspace / ("out_" + source.name)
        package = output / ("UT_" + Path(source).stem)
        if not package.exists():
            result = subprocess.run(
                [
                    "picker",
                    "export",
                    FIXTURES / source,
                    "--formal-backend",
                    "uclean",
                    "--sdir",
                    ROOT / "template",
                    "--tdir",
                    output,
                ],
                cwd=self.workspace,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return package

    def test_count_step(self):
        report = uclean_z3.verify(
            self.export("count_good.fir"), count_step, engine="z3"
        )
        self.assertEqual(report["target_signals"], ["count", "en", "reset"])
        self.assertEqual(report["default_sampling"], "before_edge")
        self.assertEqual(report["targets"][0]["verdict"], "PROVED")

    def test_step_wraps_at_255_and_bmc_fault_is_reachable(self):
        def wrap(dut):
            if dut.en and not dut.reset and dut.count == 255:
                assert after(dut.count) == 0
                cover(after(dut.count) == 0)

        good = self.export("count_good.fir")
        proof, hit = uclean_z3.verify(good, wrap)["targets"]
        self.assertEqual(proof["verdict"], "PROVED")
        self.assertEqual(hit["trace"][0]["state"], 255)
        self.assertEqual(hit["trace"][0]["next_state"], 0)
        fault = self.export("count_fault.fir")
        (target,) = uclean_z3.verify(
            fault, count_step, mode="bmc", depth=3, reset_cycles=1
        )["targets"]
        self.assertEqual(target["verdict"], "COUNTEREXAMPLE")
        self.assertEqual(target["checked_depth"], 1)
        self.assertEqual([step["next_state"] for step in target["trace"]], [0, 2])
        self.assertEqual(target["checked_cycles"], [1, 1])

    def test_signed_and_unsigned_comparisons(self):
        source = self.workspace / "mixed.fir"
        source.write_text("""FIRRTL version 1.1.0
circuit mixed :
  module mixed :
    input clk : Clock
    input delta : SInt<8>
    input x : UInt<8>
    output y : UInt<8>
    reg value : UInt<8>, clk
    value <= x
    y <= value
""")

        def check(dut):
            if dut.delta == -1:
                assert dut.delta < 0
                cover(dut.delta < 0)
            if dut.x == 255:
                assert dut.x > 0 and (dut.x >> 1) == 127 and dut.x % 16 == 15

        result = uclean_z3.verify(self.export(source), check)
        self.assertEqual(
            [t["verdict"] for t in result["targets"]], ["PROVED", "PROVED", "COVERED"]
        )

    def test_timeout_keeps_scope(self):
        import z3

        package = self.export("count_good.fir")
        with (
            patch.object(z3.Solver, "check", return_value=z3.unknown),
            patch.object(z3.Solver, "reason_unknown", return_value="timeout"),
        ):
            result = uclean_z3.verify(
                package,
                count_step,
                mode="bmc",
                depth=4,
                timeout_ms=1,
                initial_scope="init",
            )
        (target,) = result["targets"]
        self.assertEqual(target["verdict"], "UNKNOWN")
        self.assertEqual(target["reason"], "timeout")
        self.assertEqual(target["checked_depth"], 1)
        self.assertEqual(target["depth"], 4)
        self.assertEqual(target["initial_scope"], "init")
        self.assertEqual(target["trace"], [])

    def test_count_witness_and_reset(self):
        for ext in ("fir", "sv"):
            for scope in ("all", "init"):
                for variant in ("good", "fault"):
                    with self.subTest(ext=ext, scope=scope, variant=variant):
                        package = self.export(f"count_{variant}.{ext}")
                        report = uclean_z3.verify(
                            package,
                            count_step,
                            mode="step",
                            initial_scope=scope,
                            reset_cycles=int(scope == "init"),
                        )
                        self.assertEqual(report["initial_scope"], scope)
                        (target,) = report["targets"]
                        if variant == "good":
                            self.assertEqual(target["verdict"], "PROVED")
                            continue
                        self.assertEqual(target["verdict"], "COUNTEREXAMPLE")
                        trace = target["trace"]
                        self.assertEqual(len(trace), 1 + int(scope == "init"))
                        last = trace[-1]
                        self.assertEqual(last["inputs"], {"en": 1, "reset": 0})
                        self.assertEqual(last["outputs"], {"count": last["next_state"]})
                        self.assertEqual(last["next_state"], (last["state"] + 2) % 256)
                        if scope == "init":
                            self.assertEqual(trace[0]["inputs"]["reset"], 1)
                            self.assertEqual(trace[0]["next_state"], 0)
                            self.assertEqual(last["state"], 0)

    def test_filtered_witness_matches_full(self):
        def zero(dut):
            if dut.count == 7 and after(dut.count) == 8:
                assert after(dut.count) == 0
            assert after(dut.count) >= 0

        path = self.export("count_good.fir")
        module_spec = importlib.util.spec_from_file_location(
            "uclean_package", path / "uclean_package.py"
        )
        dut = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(dut)
        filtered = uclean_z3.verify(dut, zero)
        full = uclean_z3.verify(path, zero, full_export=True)
        self.assertEqual(filtered["target_signals"], ["count"])
        self.assertEqual(filtered["exported_scope"]["observation_filter"], "selected")
        self.assertEqual(full["exported_scope"]["observation_filter"], "all")
        for report in (filtered, full):
            failure, good = report["targets"]
            self.assertEqual(
                [failure["verdict"], good["verdict"]], ["COUNTEREXAMPLE", "PROVED"]
            )
            self.assertEqual(
                failure["observations"],
                [{"before_edge": {"count": 7}, "after_edge": {"count": 8}}],
            )
            self.assertEqual(failure["trace"][0]["outputs"]["count"], 8)

    def test_bmc_checks_each_prefix_and_cover(self):
        def check(dut):
            assert dut.count < 2
            cover(after(dut.count) == 2)
            cover(dut.count == 3)

        package = self.export("count_good.fir")
        for depth, verdicts in [
            (2, ["BOUNDED", "COVERED", "UNREACHED"]),
            (3, ["COUNTEREXAMPLE", "COVERED", "UNREACHED"]),
        ]:
            report = uclean_z3.verify(
                package, check, mode="bmc", depth=depth, reset_cycles=1
            )
            self.assertEqual([t["verdict"] for t in report["targets"]], verdicts)
            self.assertEqual(
                [t["checked_depth"] for t in report["targets"]], [depth, 2, depth]
            )
            self.assertEqual(
                [s["next_state"] for s in report["targets"][1]["trace"]], [0, 1, 2]
            )
            self.assertEqual(report["engine"], "z3")
            self.assertEqual(len(report["property_digest"]), 64)
            self.assertEqual(
                report["model_fingerprint"], report["targets"][0]["model_fingerprint"]
            )
            self.assertEqual(report["targets"][1]["kind"], "cover")
            self.assertTrue(report["targets"][1]["name"])

    def test_fifo_three_phases(self):
        def fill(dut):
            if dut.count == 1 and not dut.reset and dut.enq_valid and not dut.deq_ready:
                if (
                    not next_before(dut.reset)
                    and not next_before(dut.enq_valid)
                    and next_before(dut.deq_ready)
                ):
                    assert (
                        dut.enq_ready
                        and not after(dut.enq_ready)
                        and next_before(dut.enq_ready)
                        and after(dut.count) == 2
                    )
                    assert after(dut.enq_ready) and not next_before(dut.enq_ready)
                    cover(next_before(dut.enq_ready))

        path = self.export("fifo_good.fir")
        for full in (False, True):
            result = uclean_z3.verify(
                path, fill, reset_cycles=1, mode="bmc", depth=2, full_export=full
            )
            good, swap, hit = result["targets"]
            self.assertEqual(
                [good["verdict"], swap["verdict"], hit["verdict"]],
                ["BOUNDED", "COUNTEREXAMPLE", "COVERED"],
            )
            samples = swap["observations"][-1]
            self.assertEqual(
                [
                    samples[p]["enq_ready"]
                    for p in ("before_edge", "after_edge", "next_before_edge")
                ],
                [1, 0, 1],
            )
            self.assertEqual(samples["after_edge"]["count"], 2)
            self.assertEqual(swap["trace"][-1]["inputs"]["deq_ready"], 0)
            self.assertEqual(swap["observation_inputs"]["deq_ready"], 1)
            self.assertEqual(
                set(swap["trace"][-1]["outputs"]),
                {"enq_ready", "deq_valid", "deq_data"},
            )

    def test_after_only_does_not_assume_a_future_cycle(self):
        def check(dut):
            assert after(dut.count) == 0
            assert not dut.reset and dut.en and dut.count == 0
            assert dut.count == 0
            assert dut.en == 1

        spec = property_ir.compile_property(check, {"count": 8, "en": 1, "reset": 1})
        spec["assumes"] = spec["assertions"][1:3]
        spec["assertions"] = spec["assertions"][:1]
        (target,) = uclean_z3.verify(
            self.export("count_good.fir"), spec, mode="bmc", depth=2
        )["targets"]
        self.assertEqual(target["verdict"], "COUNTEREXAMPLE")
        self.assertEqual(target["checked_depth"], 1)
        self.assertEqual(target["trace"][0]["next_state"], 1)
        self.assertNotIn("observation_inputs", target)

    def test_unobservable_clock_and_wrong_width_rejected_before_solving(self):
        def clock(dut):
            assert dut.clk

        path = self.export("count_good.fir")
        with self.assertRaisesRegex(ValueError, "clk"):
            uclean_z3.verify(path, clock)

        def holding(dut):
            assert after(dut.en)

        with self.assertRaisesRegex(ValueError, "after_edge"):
            uclean_z3.verify(path, holding)
        wrong = property_ir.compile_property(
            "def check(dut):\n    assert dut.count == 0", {"count": 9}
        )
        with self.assertRaisesRegex(ValueError, "count"):
            uclean_z3.verify(path, wrong)

    def test_history_shares_input_with_next_cycle(self):
        def check(dut):
            if dut.count != 0:
                assert dut.en == 0
                cover(dut.en == 1)
            assert not dut.reset
            assert dut.count >= 0
            assert next_before(dut.en)

        spec = property_ir.compile_property(check, {"en": 1, "count": 8, "reset": 1})
        nodes = spec["nodes"]
        loc = nodes[0]["source_loc"]
        # Turn the last three expressions into IR-only judgments and history.
        equality = next(n for n in nodes if n["op"] == "eq")
        spec["ghost_state"] = [dict(name="saved", width=1, signed=False, reset_value=0)]
        spec["ghost_update"] = {"saved": spec["assertions"].pop()["root"]}
        nodes.append(
            dict(
                op="ghost", args=[], width=1, signed=False, name="saved", source_loc=loc
            )
        )
        equality["args"][1] = len(nodes) - 1
        spec["invariants"] = [spec["assertions"].pop()]
        spec["assumes"] = [spec["assertions"].pop()]
        spec["obligations"] = [
            dict(root=spec["covers"][0]["root"], kind="reachability", source_loc=loc)
        ]
        result = uclean_z3.verify(
            self.export("count_good.fir"), spec, mode="bmc", depth=3, reset_cycles=1
        )
        self.assertEqual(
            [t["verdict"] for t in result["targets"]],
            ["BOUNDED", "COVERED", "BOUNDED", "COVERED"],
        )
        self.assertEqual(result["target_signals"], ["count", "en", "reset"])
