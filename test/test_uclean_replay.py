import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from template.formal.fifo_reference import build_fifo_reference_ir


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "test/data/formal_m1"
DEMO = json.loads((FIXTURES / "manifest.json").read_text())["regressions"][
    "fifo_full_replacement"
]["stimulus"]


class ReplayContractTest(unittest.TestCase):
    def test_induction_only_counterexample_may_be_unreachable(self):
        from template.formal import uclean_replay

        obligation = {"verdict": "CTI", "replay_eligible": False, "witness": {}}
        with self.assertRaisesRegex(
            uclean_replay.ReplayRejectedError, "CTI.*unreachable"
        ):
            uclean_replay.validate_counterexample(obligation)

    def test_counterexample_without_known_provenance_is_rejected(self):
        from template.formal import uclean_replay

        for engine in (None, "untrusted", "lean", "z3"):
            with self.subTest(engine=engine):
                report = dict(engine=engine, verdict="COUNTEREXAMPLE", witness=[{}])
                with self.assertRaisesRegex(
                    uclean_replay.ReplayRejectedError, "provenance"
                ):
                    uclean_replay.validate_counterexample(report)

    def test_forged_lean_record_with_a_kernel_label_and_fake_seal_is_rejected(self):
        from template.formal import uclean_replay

        trace = [
            dict(
                state=0,
                inputs=inputs,
                next_state=0,
                outputs=dict(enq_ready=1, deq_valid=0, deq_data=0),
            )
            for inputs in DEMO[:2]
        ]
        submission = dict(sampling="before_edge", initial_scope="init", witness=trace)
        report = dict(
            **submission,
            command="audit-lean",
            version=1,
            exit_code=0,
            verdict="COUNTEREXAMPLE",
            verifier="lean_kernel",
            verification_mode="kernel_step_witness",
            cache=False,
            search=False,
            lrat_replayed=False,
            axioms=[],
            sha256="0" * 64,
            bindings=dict(
                verdict="COUNTEREXAMPLE",
                model_sha256="0" * 64,
                witness_sha256="0" * 64,
                submission=submission,
            ),
        )
        with self.assertRaisesRegex(
            uclean_replay.ReplayRejectedError, "audit provenance"
        ):
            uclean_replay.validate_counterexample(report)


class VerilatorReplayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(TemporaryDirectory()))
        for top in ("fifo_fault", "fifo_good"):
            process = subprocess.run(
                [
                    "picker",
                    "export",
                    FIXTURES / f"{top}.sv",
                    "--formal-backend",
                    "uclean",
                    "--build-threads",
                    "2",
                    "--sdir",
                    ROOT / "template",
                    "--tdir",
                    cls.root / top,
                ],
                cwd=cls.root,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if process.returncode:
                raise RuntimeError(process.stdout + process.stderr)
        cls.fault = cls.root / "fifo_fault" / "UT_fifo_fault"
        cls.good = cls.root / "fifo_good" / "UT_fifo_good"

    def test_live_z3_fixed_stimulus_reproduces_the_fault_on_verilator(self):
        from template.formal import uclean_replay, uclean_z3

        report = uclean_z3.prove_induction(
            self.fault,
            build_fifo_reference_ir(),
            depth=4,
            stimulus_prefix=DEMO,
        )
        self.assertEqual(report["verdict"], "COUNTEREXAMPLE", report["reason"])
        replay = uclean_replay.replay(report, self.fault, good_dut_package=self.good)
        self.assertTrue(replay["witness_match"], replay["witness_mismatches"])
        failure = replay["first_mismatch"]
        self.assertEqual(
            (
                failure["edge"],
                failure["expected_deq_data"],
                failure["actual_deq_data"],
                failure["property_passed"],
            ),
            (5, 0x22, 0x33, False),
        )
        replacement = failure["full_replacement_event"]
        self.assertEqual(
            (
                replacement["edge"],
                replacement["before_edge"]["deq_data"],
                replacement["after_edge"]["deq_data"],
            ),
            (4, 0x11, 0x33),
        )
        comparison = replay["good_design_comparison"]
        self.assertTrue(comparison["property_passed"])
        self.assertEqual([r["inputs"] for r in comparison["cycles"]], DEMO)
        self.assertEqual(comparison["cycles"][4]["before_edge"]["deq_data"], 0x22)

    def test_replay_writes_the_four_json_artifacts(self):
        from template.formal import uclean_replay, uclean_z3

        report = uclean_z3.prove_induction(
            self.fault,
            build_fifo_reference_ir(),
            depth=4,
            stimulus_prefix=DEMO,
        )
        output = self.root / "replay"
        replay = uclean_replay.replay(
            report,
            self.fault,
            good_dut_package=self.good,
            output_dir=output,
        )
        expected = {
            "original_counterexample.json": report,
            "per_cycle_simulation.json": replay["cycles"],
            "first_mismatch.json": replay["first_mismatch"],
            "good_design_comparison.json": replay["good_design_comparison"],
        }
        self.assertEqual({p.name for p in output.iterdir()}, expected.keys())
        for filename, value in expected.items():
            with self.subTest(filename=filename):
                self.assertEqual(json.loads((output / filename).read_text()), value)

    def test_lean_kernel_witness_replays_with_before_edge_sampling(self):
        from template.formal import uclean_lean, uclean_replay, uclean_z3

        candidate = uclean_z3.prove_induction(
            self.fault,
            build_fifo_reference_ir(),
            depth=4,
            stimulus_prefix=DEMO,
        )["counterexample"]["trace"]
        witness = [
            dict(
                state=step["state"],
                inputs=step["inputs"],
                next_state=step["next_state"],
                outputs={
                    port: step["observations"]["before_edge"][port]
                    for port in step["outputs"]
                },
            )
            for step in candidate
        ]
        (verified,) = uclean_lean.verify(
            self.fault,
            "def check(dut):\n    assert not dut.deq_valid or dut.deq_data == 34",
            initial_scope="init",
            reset_cycles=1,
            witness=witness,
        )
        self.assertEqual(verified["verdict"], "COUNTEREXAMPLE", verified["reason"])
        self.assertTrue(verified["rechecked"])
        self.assertEqual(verified["verifier"], "lean_kernel")
        for report in (verified, verified["audit_record"]):
            with self.subTest(source=report.get("command", report.get("engine"))):
                replay = uclean_replay.replay(
                    report, self.fault, good_dut_package=self.good
                )
                self.assertTrue(replay["witness_match"], replay["witness_mismatches"])
                failure = replay["first_mismatch"]
                self.assertEqual(
                    (
                        failure["edge"],
                        failure["expected_deq_data"],
                        failure["actual_deq_data"],
                    ),
                    (5, 0x22, 0x33),
                )
                self.assertTrue(replay["good_design_comparison"]["property_passed"])

    def test_live_z3_unconstrained_depth_four_and_depth_three_rejections(self):
        from template.formal import uclean_replay, uclean_z3

        depth3 = uclean_z3.prove_induction(
            self.fault, build_fifo_reference_ir(), depth=3
        )
        self.assertEqual(depth3["verdict"], "UNKNOWN")
        for non_replayable in (depth3, depth3["obligations"]["preservation"]):
            with self.assertRaises(uclean_replay.ReplayRejectedError):
                uclean_replay.replay(non_replayable, self.fault)

        depth4 = uclean_z3.prove_induction(
            self.fault, build_fifo_reference_ir(), depth=4
        )
        self.assertEqual(depth4["verdict"], "COUNTEREXAMPLE")
        replay = uclean_replay.replay(depth4, self.fault, good_dut_package=self.good)
        self.assertTrue(replay["witness_match"], replay["witness_mismatches"])
        self.assertEqual(replay["first_mismatch"]["edge"], 5)
        self.assertFalse(replay["first_mismatch"]["property_passed"])
        self.assertTrue(replay["good_design_comparison"]["property_passed"])

    def test_tampered_witness_output_flags_witness_mismatch(self):
        from copy import deepcopy
        from template.formal import uclean_replay, uclean_z3

        report = uclean_z3.prove_induction(
            self.fault,
            build_fifo_reference_ir(),
            depth=4,
            stimulus_prefix=DEMO,
        )
        tampered = deepcopy(report)
        tampered["counterexample"]["trace"][-1]["outputs"]["deq_data"] ^= 0xFF
        replay = uclean_replay.replay(tampered, self.fault)
        self.assertFalse(replay["witness_match"])
        self.assertTrue(
            any(
                m["edge"] == 5 and m["port"] == "deq_data"
                for m in replay["witness_mismatches"]
            ),
            replay["witness_mismatches"],
        )


class ReplayEvaluationTest(unittest.TestCase):
    def test_fifo_property_checks_the_head_before_the_rising_edge(self):
        from template.formal import uclean_replay

        samples = [
            dict(
                inputs=inputs,
                before_edge=dict(enq_ready=1, deq_valid=valid, deq_data=head),
            )
            for inputs, (valid, head) in zip(
                DEMO, ((0, 0), (0, 0), (1, 0x11), (1, 0x11), (1, 0x33))
            )
        ]
        cycles = uclean_replay.evaluate_fifo_trace(samples)
        self.assertEqual(
            [r["property_passed"] for r in cycles], [None, True, True, True, False]
        )
        self.assertTrue(cycles[3]["full_replacement"])
        self.assertEqual(
            cycles[3]["ghost_after"], dict(ref_count=2, ref_slot0=0x22, ref_slot1=0x33)
        )
        self.assertEqual(
            (cycles[4]["expected_deq_data"], cycles[4]["actual_deq_data"]), (0x22, 0x33)
        )

    def test_witness_requires_a_connected_trace_starting_at_reset_edge_one(self):
        from template.formal import uclean_replay

        trace = [
            dict(edge=1, state=0, next_state=0, inputs={"reset": 1}),
            dict(edge=2, state=0, next_state=1, inputs={"reset": 0}),
        ]
        report = dict(
            engine="z3",
            verdict="COUNTEREXAMPLE",
            replay_eligible=True,
            model_fingerprint="a" * 64,
            property_digest="b" * 64,
            counterexample=dict(edge=2, trace=trace),
        )
        for steps, diagnostic in (
            ([dict(trace[0], inputs={"reset": 0}), trace[1]], "edge 1.*reset"),
            ([trace[0], dict(trace[1], edge=3)], "disconnected.*edge 2"),
            ([trace[0], dict(trace[1], state=17)], "disconnected.*edge 2"),
        ):
            with self.subTest(diagnostic=diagnostic):
                report["counterexample"]["trace"] = steps
                with self.assertRaisesRegex(
                    uclean_replay.ReplayRejectedError, diagnostic
                ):
                    uclean_replay.validate_counterexample(report)
