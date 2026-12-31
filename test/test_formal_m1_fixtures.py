"""Public seam tests for the portable M1 prototype fixtures."""

import hashlib
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from template.formal import m1_fixtures


FIXTURES = Path(__file__).resolve().parent / "data" / "formal_m1"
FIFO_FILL_AND_POP = (
    {"reset": 1, "enq_valid": 0, "enq_data": 0, "deq_ready": 0},
    {"reset": 0, "enq_valid": 1, "enq_data": 0x11, "deq_ready": 0},
    {"reset": 0, "enq_valid": 1, "enq_data": 0x22, "deq_ready": 0},
    {"reset": 0, "enq_valid": 0, "enq_data": 0, "deq_ready": 1},
)
FIFO_FULL_REPLACEMENT = FIFO_FILL_AND_POP[:3] + (
    {"reset": 0, "enq_valid": 1, "enq_data": 0x33, "deq_ready": 1},
    {"reset": 0, "enq_valid": 0, "enq_data": 0, "deq_ready": 1},
)


class FixtureManifestTest(unittest.TestCase):
    def setUp(self):
        workspace = self.enterContext(TemporaryDirectory())
        self.root = Path(workspace) / "fixtures"
        shutil.copytree(FIXTURES, self.root)

    def test_changed_run_spec_invalidates_prototype_reference(self):
        path = self.root / "manifest.json"
        original = path.read_text(encoding="utf-8")
        for field in (
            "config",
            "sampling",
            "initial",
            "assume",
            "verdicts",
            "regressions",
        ):
            with self.subTest(field=field):
                manifest = json.loads(original)
                manifest[field] = {"changed": True}
                path.write_text(json.dumps(manifest), encoding="utf-8")
                with self.assertRaisesRegex(
                    ValueError, f"Stale prototype reference: {field}"
                ):
                    m1_fixtures.load_manifest(self.root)

    def test_rejects_missing_or_relabelled_prototype_reference(self):
        path = self.root / "manifest.json"
        original = path.read_text(encoding="utf-8")
        for changed in (None, {"kind": "native-proof"}):
            with self.subTest(reference=changed):
                manifest = json.loads(original)
                manifest["prototype_reference"] = changed
                path.write_text(json.dumps(manifest), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "must be reference-only"):
                    m1_fixtures.load_manifest(self.root)

    def test_rejects_ambiguous_manifest_with_duplicate_sampling_key(self):
        path = self.root / "manifest.json"
        original = path.read_text(encoding="utf-8")
        duplicate = '{"sampling":{"before_edge":"after_edge"},' + original[1:]
        path.write_text(duplicate, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Duplicate manifest key: sampling"):
            m1_fixtures.load_manifest(self.root)

    def test_rejects_personal_paths_in_manifest_and_rtl(self):
        path = self.root / "manifest.json"
        original = path.read_text(encoding="utf-8")
        personal_path = "/".join(
            ("", "home", "example-user", "checkout", "fifo_good.sv")
        )
        manifest = json.loads(original)
        manifest["sources"][personal_path] = manifest["sources"]["fifo_good.sv"]
        path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Non-portable path in manifest"):
            m1_fixtures.load_manifest(self.root)

        path.write_text(original, encoding="utf-8")
        source = self.root / "fifo_good.sv"
        source.write_bytes(source.read_bytes() + f"// {personal_path}\n".encode())
        with self.assertRaisesRegex(ValueError, "Non-portable path in fifo_good.sv"):
            m1_fixtures.load_manifest(self.root)

    def test_reports_missing_source(self):
        (self.root / "fifo_good.fir").unlink()
        with self.assertRaisesRegex(
            ValueError, r"Missing fixture source: fifo_good\.fir"
        ):
            m1_fixtures.load_manifest(self.root)

    def test_modified_source_invalidates_reference_even_if_source_hash_is_updated(self):
        path = self.root / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        for name, digest in manifest["sources"].items():
            with self.subTest(source=name):
                source = self.root / name
                original = source.read_bytes()
                changed = original + b"\n"
                source.write_bytes(changed)
                try:
                    with self.assertRaisesRegex(ValueError, "Source SHA-256 mismatch"):
                        m1_fixtures.load_manifest(self.root)
                    manifest["sources"][name] = hashlib.sha256(changed).hexdigest()
                    path.write_text(json.dumps(manifest), encoding="utf-8")
                    with self.assertRaisesRegex(
                        ValueError, "Stale prototype reference: sources"
                    ):
                        m1_fixtures.load_manifest(self.root)
                finally:
                    source.write_bytes(original)
                    manifest["sources"][name] = digest
                    path.write_text(json.dumps(manifest), encoding="utf-8")

    def test_loads_all_versioned_reference_only_fixtures(self):
        manifest = m1_fixtures.load_manifest(self.root)
        self.assertEqual(
            (
                manifest["schema_version"],
                manifest["fixture_version"],
                manifest["prototype_reference"]["kind"],
            ),
            (1, 1, "reference-only"),
        )
        self.assertEqual(
            set(manifest["sources"]),
            {
                "count_good.sv",
                "count_good.fir",
                "count_fault.sv",
                "count_fault.fir",
                "fifo_good.sv",
                "fifo_good.fir",
                "fifo_fault.sv",
                "fifo_fault.fir",
            },
        )

    def test_manifest_records_separate_prototype_and_native_evidence(self):
        boundary = m1_fixtures.load_manifest(self.root)["config"]["boundary"]
        self.assertEqual(
            boundary,
            {
                "prototype_source_extension": ".sv",
                "native_source_extension": ".fir",
                "native_verdicts": "must-be-produced-independently",
            },
        )


class PrototypeRegressionTest(unittest.TestCase):
    def setUp(self):
        self.specs = m1_fixtures.load_manifest(FIXTURES)["regressions"]

    def test_manifest_freezes_the_executed_shared_regressions(self):
        specs = self.specs
        phases = specs["fifo_three_phase"]
        fault = specs["fifo_full_replacement"]
        self.assertEqual(tuple(phases["stimulus"]), FIFO_FILL_AND_POP)
        self.assertEqual(tuple(fault["stimulus"]), FIFO_FULL_REPLACEMENT)
        good_fifo = m1_fixtures.Prototype(FIXTURES, "fifo_good")
        bad_fifo = m1_fixtures.Prototype(FIXTURES, "fifo_fault")
        self.assertEqual(
            list(good_fifo.fifo_ready_observations(phases["stimulus"], phases["edge"])),
            phases["enq_ready"],
        )
        witness = bad_fifo.replay(fault["stimulus"])
        self.assertEqual(
            {
                key: getattr(witness, key)
                for key in ("verdict", "edge", "signal", "expected", "actual")
            },
            fault["fault_replay"],
        )
        self.assertEqual(
            good_fifo.replay(fault["stimulus"]).verdict, fault["good_replay"]
        )

    def test_fifo_cover_distinguishes_full_from_unreachable_count_three(self):
        fifo = m1_fixtures.Prototype(FIXTURES, "fifo_good")
        observations = []
        for spec in self.specs["fifo_cover"]:
            target, depth = spec["target"], spec["post_reset_depth"]
            result = fifo.cover_count(target, depth)
            self.assertEqual(
                (result.verdict, result.edge), (spec["verdict"], spec.get("edge"))
            )
            observations.append((target, depth, result.verdict, result.edge))
        self.assertEqual(
            observations,
            [
                (2, 2, "COVERED", 3),
                (2, 1, "UNREACHED", None),
                (3, 4, "UNREACHED", None),
            ],
        )

    def test_good_fifo_is_proved_from_reset_with_reference_queue(self):
        fifo = m1_fixtures.Prototype(FIXTURES, "fifo_good")
        spec = self.specs["fifo_good_proof"]
        self.assertEqual(fifo.prove(spec["post_reset_depth"]).verdict, "PROVED")
        self.assertEqual(spec["verdict"], "PROVED")

    def test_fifo_fault_cti_does_not_classify_as_a_reachable_failure_at_depth_three(
        self,
    ):
        fifo = m1_fixtures.Prototype(FIXTURES, "fifo_fault")
        expected = {"inductive_step": "CTI", "prove": "UNKNOWN", "bounded": "BOUNDED"}
        self.assertEqual(self.specs["fifo_full_replacement"]["fault_depth_3"], expected)
        self.assertEqual(
            {
                "inductive_step": fifo.inductive_step().verdict,
                "prove": fifo.prove(3).verdict,
                "bounded": fifo.bounded(3).verdict,
            },
            expected,
        )
        self.assertEqual(fifo.prove(4).verdict, "COUNTEREXAMPLE")

    def test_five_edge_replay_exposes_stale_fifo_head_only_in_fault(self):
        fault = m1_fixtures.Prototype(FIXTURES, "fifo_fault")
        good = m1_fixtures.Prototype(FIXTURES, "fifo_good")
        result = fault.replay(FIFO_FULL_REPLACEMENT)
        self.assertEqual(
            (
                result.verdict,
                result.edge,
                result.signal,
                result.expected,
                result.actual,
                result.inputs,
            ),
            ("COUNTEREXAMPLE", 5, "deq_data", 0x22, 0x33, FIFO_FULL_REPLACEMENT),
        )
        self.assertEqual(good.replay(FIFO_FULL_REPLACEMENT).verdict, "BOUNDED")

    def test_fifo_fault_has_no_reachable_interface_failure_through_depth_three(self):
        fifo = m1_fixtures.Prototype(FIXTURES, "fifo_fault")
        self.assertEqual(fifo.bounded(3).verdict, "BOUNDED")
        result = fifo.bounded(4)
        self.assertEqual(
            (result.verdict, result.edge, result.signal),
            ("COUNTEREXAMPLE", 5, "deq_data"),
        )
        self.assertEqual(
            self.specs["fifo_full_replacement"]["fault_depth_4"],
            {"bounded": result.verdict, "first_failure_edge": result.edge},
        )

    def test_fifo_three_distinct_sampling_phases(self):
        fifo = m1_fixtures.Prototype(FIXTURES, "fifo_good")
        self.assertEqual(
            fifo.fifo_ready_observations(FIFO_FILL_AND_POP, edge=3), (1, 0, 1)
        )

    def test_count_good_is_proved_for_arbitrary_counts_and_inputs(self):
        spec = self.specs["count"]
        result = m1_fixtures.Prototype(FIXTURES, "count_good").prove(
            spec["post_reset_depth"]
        )
        self.assertEqual(result.verdict, "PROVED")
        self.assertEqual(spec["good_proof"], result.verdict)

    def test_count_fault_is_reachable_on_first_enabled_edge(self):
        spec = self.specs["count"]
        result = m1_fixtures.Prototype(FIXTURES, "count_fault").bounded(
            spec["post_reset_depth"]
        )
        self.assertEqual(
            (
                result.verdict,
                result.edge,
                result.signal,
                result.expected,
                result.actual,
            ),
            ("COUNTEREXAMPLE", 2, "count", 1, 2),
        )
        self.assertEqual(
            spec["fault"], {key: getattr(result, key) for key in spec["fault"]}
        )
