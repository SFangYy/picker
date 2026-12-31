"""Lean FIFO induction and concrete U04 replay through native Picker exports."""

import hashlib
import importlib.util
import json
import shutil
import subprocess
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from template.formal import property_ir, uclean_lean
from template.formal.fifo_reference import build_fifo_reference_ir


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "test/data/formal_m1"


@unittest.skipUnless(
    all(shutil.which(tool) for tool in ("picker", "uclean", "lean", "lake"))
    and all(importlib.util.find_spec(lib) for lib in ("uclean", "z3")),
    "requires picker, uclean, Lean and z3",
)
class LeanFifoInductionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workspace = Path(cls.enterClassContext(TemporaryDirectory()))
        cls.spec = property_ir.to_json(build_fifo_reference_ir())

    def export(self, design, ext):
        output = self.workspace / f"{design}_{ext}"
        package = output / f"UT_{design}"
        if not package.exists():
            process = subprocess.run(
                [
                    "picker",
                    "export",
                    FIXTURES / f"{design}.{ext}",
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
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        return package

    def model(self, package):
        if not (package / "uclean-export.json").is_file():
            package = package / "uclean_package"
        metadata = json.loads((package / "uclean-export.json").read_text())
        return package / metadata["model"]

    def test_good_firrtl_proves_the_serialized_property_for_arbitrary_cycles(self):
        result = uclean_lean.prove_induction(
            self.export("fifo_good", "fir"),
            self.spec,
            depth=0,
            equivalent_package=self.export("fifo_good", "sv"),
        )
        self.assertEqual(
            result["verdict"],
            "PROVED",
            (
                result["reason"],
                {name: row["reason"] for name, row in result["obligations"].items()},
            ),
        )
        self.assertEqual(
            result["property_digest"], hashlib.sha256(self.spec.encode()).hexdigest()
        )
        for name in ("init", "preservation", "safety"):
            with self.subTest(obligation=name):
                self.assertEqual(result["obligations"][name]["verdict"], "PROVED")
                self.assertTrue(result["obligations"][name]["rechecked"])
        self.assertTrue(result["rechecked"])
        self.assertEqual(result["verifier"], "lean_kernel")
        record = result["audit_record"]
        self.assertTrue(record["lrat_replayed"])
        self.assertFalse(record["cache"])
        self.assertFalse(record["search"])
        statement = record["bindings"]["submission"]["statement"]
        self.assertIn("(n : Nat)", statement)
        self.assertIn(result["property_digest"], statement)
        self.assertTrue(result["frontend_equivalence"]["step_agreement"])

    def test_good_rtlil_proves_the_same_property_and_checks_frontend_agreement(self):
        import uclean

        rtlil = self.export("fifo_good", "sv")
        firrtl = self.export("fifo_good", "fir")
        result = uclean_lean.prove_induction(
            rtlil,
            self.spec,
            depth=0,
            equivalent_package=firrtl,
            artifact_dir=self.workspace,
        )
        self.assertEqual(
            result["verdict"],
            "PROVED",
            (
                result["reason"],
                {name: row["reason"] for name, row in result["obligations"].items()},
            ),
        )

        self.assertEqual(
            result["property_digest"], hashlib.sha256(self.spec.encode()).hexdigest()
        )
        evidence = result["frontend_equivalence"]
        self.assertEqual(evidence["verdict"], "PROVED", evidence)
        self.assertTrue(evidence["step_agreement"])
        self.assertEqual(set(evidence["models"]), {"native_firrtl", "native_rtlil"})
        model = evidence["models"]["native_rtlil"]
        record = result["audit_record"]
        self.assertEqual(model["model_fingerprint"], result["model_fingerprint"])
        self.assertEqual(model["model_sha256"], record["bindings"]["model_sha256"])
        self.assertEqual(record["initial_scope"], "all")
        self.assertEqual(
            record["bindings"]["submission"]["assumptions"], "i.«reset» = 1#1"
        )
        self.assertTrue(record["axioms"])
        self.assertTrue(result["rechecked"])
        self.assertEqual(
            uclean.verify_audit_record(
                self.model(rtlil),
                result["submission_path"],
                result["audit_record_path"],
            ),
            record,
        )

    def test_fault_depth_three_has_no_replayable_failure_or_unchecked_cti(self):
        for ext in ("fir", "sv"):
            with self.subTest(ext=ext):
                result = uclean_lean.prove_induction(
                    self.export("fifo_fault", ext), self.spec, depth=3
                )
                self.assertEqual(result["verdict"], "UNKNOWN")
                self.assertFalse(result["replay_eligible"])
                self.assertIsNone(result["counterexample"])
                self.assertEqual(result["reachability"]["verdict"], "UNKNOWN")
                self.assertEqual(result["reachability"]["post_reset_depth_limit"], 3)
                self.assertEqual(result["checked_post_reset_depth"], 0)
                self.assertEqual(
                    {
                        name: row["verdict"]
                        for name, row in result["obligations"].items()
                    },
                    {"init": "PROVED", "preservation": "UNKNOWN", "safety": "PROVED"},
                )
                self.assertFalse(
                    result["obligations"]["preservation"]["replay_eligible"]
                )

    def demo_candidate(self, package):
        from template.formal import uclean_z3

        manifest = json.loads((FIXTURES / "manifest.json").read_text())
        demo = manifest["regressions"]["fifo_full_replacement"]
        result = uclean_z3.prove_induction(
            package,
            property_ir.from_json(self.spec),
            depth=4,
            stimulus_prefix=demo["stimulus"],
        )
        self.assertEqual(result["verdict"], "COUNTEREXAMPLE")
        return result["counterexample"]

    def test_kernel_checked_preservation_cti_is_never_a_reachable_failure(self):
        from template.formal import uclean_z3

        package = self.export("fifo_fault", "fir")
        found = uclean_z3.prove_induction(
            package, property_ir.from_json(self.spec), depth=3
        )
        cti = found["obligations"]["preservation"]["witness"]
        result = uclean_lean.prove_induction(
            package,
            self.spec,
            depth=3,
            obligation_candidates={"preservation": cti},
            candidate_finder="z3",
        )
        self.assertEqual(result["verdict"], "UNKNOWN")
        self.assertFalse(result["replay_eligible"])
        self.assertIsNone(result["counterexample"])
        preservation = result["obligations"]["preservation"]
        self.assertEqual(preservation["verdict"], "CTI", preservation["reason"])
        self.assertFalse(preservation["replay_eligible"])
        self.assertTrue(preservation["rechecked"])
        self.assertEqual(preservation["verifier"], "lean_kernel")
        self.assertEqual(preservation["witness"], cti)

    def test_fault_depth_four_audits_the_first_violation_on_both_frontends(self):
        import uclean

        for ext, peer in (("fir", "sv"), ("sv", "fir")):
            with self.subTest(ext=ext):
                package = self.export("fifo_fault", ext)
                candidate = self.demo_candidate(package)
                result = uclean_lean.prove_induction(
                    package,
                    self.spec,
                    depth=4,
                    candidate=candidate,
                    candidate_finder="z3",
                    equivalent_package=self.export("fifo_fault", peer),
                    artifact_dir=self.workspace,
                )
                self.assertEqual(result["verdict"], "COUNTEREXAMPLE", result["reason"])
                self.assertTrue(result["replay_eligible"])
                self.assertTrue(result["rechecked"])
                self.assertEqual(result["checked_post_reset_depth"], 4)
                self.assertTrue(result["frontend_equivalence"]["step_agreement"])
                self.assertEqual(result["reachability_scope"], "reset_reachable_trace")
                self.assertEqual(result["candidate_finder"], "z3")
                self.assertEqual(result["verifier"], "lean_kernel")
                self.assertEqual(result["verification_mode"], "kernel_step_witness")
                trace = result["counterexample"]["trace"]
                self.assertEqual(result["counterexample"]["edge"], 5)
                self.assertEqual(trace, candidate["trace"])
                self.assertEqual([step["edge"] for step in trace], [1, 2, 3, 4, 5])
                self.assertEqual(trace[-1]["expected_deq_data"], 0x22)
                self.assertEqual(trace[-1]["actual_deq_data"], 0x33)
                self.assertEqual(
                    uclean.verify_audit_record(
                        self.model(package),
                        result["submission_path"],
                        result["audit_record_path"],
                    ),
                    result["audit_record"],
                )

    def test_tampered_witness_or_saved_audit_cannot_be_replayed(self):
        package = self.export("fifo_fault", "sv")
        candidate = self.demo_candidate(package)
        result = uclean_lean.verify_induction_candidate(
            package,
            self.spec,
            candidate,
            depth=4,
            candidate_finder="z3",
            artifact_dir=self.workspace,
        )
        self.assertEqual(result["verdict"], "COUNTEREXAMPLE", result["reason"])
        record = result["audit_record_path"]
        for field, name in (
            ("state", None),
            ("next_state", None),
            ("outputs", "deq_data"),
            ("inputs", "enq_data"),
            ("ghost_before", "ref_slot0"),
            ("ghost_after", "ref_slot1"),
            ("expected_deq_data", None),
            ("actual_deq_data", None),
        ):
            with self.subTest(field=field):
                changed = deepcopy(candidate)
                last = changed["trace"][-1]
                if name is None:
                    last[field] ^= 1
                else:
                    last[field][name] ^= 1
                # These changes contradict the concrete inputs, outputs or ghost history.
                self.assert_rejected(
                    uclean_lean.verify_induction_candidate(
                        package,
                        self.spec,
                        changed,
                        depth=4,
                    )
                )
        changed = deepcopy(candidate)
        # Final lookahead is irrelevant to this trace, but replay binds its bytes.
        changed["trace"][-1]["observation_inputs"]["enq_data"] ^= 1
        self.assert_rejected(
            uclean_lean.verify_induction_candidate(
                package,
                self.spec,
                changed,
                depth=4,
                candidate_finder="z3",
                saved_audit_record=record,
            )
        )
        self.assert_rejected(
            uclean_lean.verify_induction_candidate(
                package,
                self.spec + "\n",
                candidate,
                depth=4,
                candidate_finder="z3",
                saved_audit_record=record,
            )
        )
        broken = self.workspace / "tampered-record.json"
        saved = result["audit_record"]
        saved["sha256"] = "0" * 64
        broken.write_text(json.dumps(saved))
        self.assert_rejected(
            uclean_lean.verify_induction_candidate(
                package,
                self.spec,
                candidate,
                depth=4,
                candidate_finder="z3",
                saved_audit_record=broken,
            )
        )

    def assert_rejected(self, result):
        self.assertEqual(result["verdict"], "UNKNOWN")
        self.assertFalse(result["replay_eligible"])
        self.assertFalse(result["rechecked"])
        self.assertIsNone(result["counterexample"])
