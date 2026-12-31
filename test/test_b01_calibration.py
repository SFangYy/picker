"""B01 manifest and executable calibration contracts."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
import unittest

from template.formal import benchmark_calibration as b01


FIXTURES = Path(__file__).resolve().parent / "data/benchmarks/b01_calibration"


class ManifestTest(unittest.TestCase):
    def test_loads_versioned_rtl_and_rejects_tampered_source(self):
        with TemporaryDirectory() as scratch:
            fixtures = Path(scratch) / "b01"
            shutil.copytree(FIXTURES, fixtures)
            manifest = b01.load_manifest(fixtures)
            rtl = fixtures / "grant_arbiter.sv"
            self.assertEqual(manifest["schema_version"], 1)
            self.assertEqual(
                manifest["sources"][rtl.name], sha256(rtl.read_bytes()).hexdigest()
            )
            with rtl.open("ab") as source:
                source.write(b"\n// changed\n")
            with self.assertRaisesRegex(
                ValueError, "SHA-256 mismatch: grant_arbiter.sv"
            ):
                b01.load_manifest(fixtures)

    def test_rejects_old_new_comparisons_that_change_the_calibration_contract(self):
        old = b01.run_spec(b01.load_manifest(), "b01.grant", "good")
        b01.verify_same_source_alignment(old, deepcopy(old))
        for field, mutation in (
            ("rtl_sha256", "0" * 64),
            ("top_module", "AnotherGrant"),
            ("defines", ["BROKEN_GRANT"]),
            ("params", {"LANES": 5}),
            ("reset", {**old["reset"], "asserted": 0}),
            ("sampling_phase", {"request": "before_edge", "grant": "before_edge"}),
            (
                "cycle_window",
                {key: edge + 1 for key, edge in old["cycle_window"].items()},
            ),
            (
                "predicate_scope",
                {**old["predicate_scope"], "lsb_priority": "grant == request"},
            ),
            (
                "predicate_scope",
                {
                    "grant_requires_request": old["predicate_scope"][
                        "grant_requires_request"
                    ]
                },
            ),
        ):
            with self.subTest(field=field, mutation=mutation):
                with self.assertRaisesRegex(ValueError, field):
                    b01.verify_same_source_alignment(old, {**old, field: mutation})
        incomplete = {
            key: value for key, value in old.items() if key != "predicate_scope"
        }
        with self.assertRaisesRegex(ValueError, "predicate_scope"):
            b01.verify_same_source_alignment(incomplete, incomplete)

    def test_matching_but_empty_alignment_evidence_is_rejected(self):
        valid = b01.run_spec(b01.load_manifest(), "b01.grant", "good")
        for field, value in (
            ("rtl_sha256", "unknown"),
            ("cycle_window", {"first": 2}),
            ("reset", {"signal": "rst"}),
            ("predicate_scope", {}),
        ):
            with self.subTest(field=field):
                invalid = {**valid, field: value}
                with self.assertRaisesRegex(ValueError, field):
                    b01.verify_same_source_alignment(invalid, deepcopy(invalid))

    def test_external_sq_archive_is_reported_missing_and_cannot_claim_local_rtl(self):
        with TemporaryDirectory() as scratch:
            fixtures = Path(scratch) / "b01"
            shutil.copytree(FIXTURES, fixtures)
            manifest = b01.load_manifest(fixtures)
            self.assertEqual(
                b01.provenance_diagnostics(manifest),
                (
                    {
                        "benchmark_id": "b01.sq.xiangshan",
                        "code": "external_unavailable_in_repo",
                        "artifact": "original_49_assertions",
                        "verified_sha256": None,
                    },
                ),
            )
            archive = manifest["archives"]["b01.sq.xiangshan"]
            self.assertEqual(
                (archive["source_commit"], archive["assertion_count"]),
                ("e716c7658", 49),
            )
            for field, value in (
                ("source", "sq_calibration_mini.sv"),
                (
                    "verified_external_assertions_sha256",
                    manifest["sources"]["grant_arbiter.sv"],
                ),
                ("version_kind", "standalone_independent_reference"),
            ):
                with self.subTest(field=field):
                    tampered = deepcopy(manifest)
                    tampered["archives"]["b01.sq.xiangshan"][field] = value
                    (fixtures / "manifest.json").write_text(json.dumps(tampered))
                    with self.assertRaisesRegex(ValueError, "external SQ provenance"):
                        b01.load_manifest(fixtures)

    def test_blind_set_rejects_calibration_ids_and_their_variants(self):
        manifest = b01.load_manifest()
        self.assertIs(manifest["calibration_only"], True)
        self.assertIs(manifest["excluded_from_blind_test"], True)
        b01.assert_not_in_blind_test(iter(["b03.other"]))
        for blind_id in (
            "b01.grant",
            "b01.grant.fault",
            "b01.sq.mini",
            "b01.sq.xiangshan",
        ):
            with self.subTest(blind_id=blind_id):
                with self.assertRaisesRegex(
                    ValueError, "blind test.*" + re.escape(blind_id)
                ):
                    b01.assert_not_in_blind_test(iter(["b03.other", blind_id]))


class ExecutableCalibrationTest(unittest.TestCase):
    def test_runner_rejects_a_drifted_manifest_even_if_both_styles_would_share_it(self):
        with TemporaryDirectory() as scratch:
            fixtures = Path(scratch) / "b01"
            shutil.copytree(FIXTURES, fixtures)
            manifest = b01.load_manifest(fixtures)
            for key, value in (
                ("cycle_window", {"first": 3, "last": 5}),
                ("predicate_scope", {"lsb_priority": "grant == request"}),
            ):
                with self.subTest(key=key):
                    changed = deepcopy(manifest)
                    changed["benchmarks"]["b01.grant"][key] = value
                    (fixtures / "manifest.json").write_text(json.dumps(changed))
                    with self.assertRaisesRegex(ValueError, key):
                        b01.run_arbiter(root=fixtures)

    def test_grant_proves_both_styles_and_agrees_with_all_64_reference_requests(self):
        result = b01.run_arbiter()
        self.assertEqual(
            (result.old_verdict, result.new_verdict, result.reference_verdict),
            ("PROVED", "PROVED", "PROVED"),
        )
        self.assertEqual(result.equivalent, ("grant",))
        self.assertEqual(result.reference_cases, 64)
        self.assertIsNone(result.witness)

    def test_grant_fault_has_reference_confirmed_post_reset_witness(self):
        result = b01.run_arbiter("fault")
        self.assertEqual(
            (result.old_verdict, result.new_verdict, result.reference_verdict),
            ("COUNTEREXAMPLE",) * 3,
        )
        witness = result.witness
        self.assertEqual(
            (
                witness.edge,
                witness.inputs[-1]["request"],
                witness.actual,
                witness.expected,
            ),
            (2, 32, 1, 32),
        )
        self.assertEqual([row["rst"] for row in witness.inputs], [1, 0])

    def test_sq_mini_proves_compact_and_all_49_standalone_guarded_checks(self):
        result = b01.run_sq()
        self.assertEqual(result.version_kind, "standalone_independent_reference")
        self.assertEqual(
            (result.old_verdict, result.new_verdict, result.reference_verdict),
            ("PROVED", "PROVED", "PROVED"),
        )
        self.assertEqual(result.expanded_assertions, 49)
        self.assertEqual(result.equivalent, tuple(range(1, 8)))
        self.assertEqual(result.reference_cases, 128)
        self.assertEqual(result.failing_slots, ())
        self.assertEqual(result.diagnostics[0]["code"], "external_unavailable_in_repo")

    def test_sq_slot4_fault_is_reported_by_both_styles_after_reset(self):
        result = b01.run_sq("fault")
        self.assertEqual(
            (result.old_verdict, result.new_verdict, result.reference_verdict),
            ("COUNTEREXAMPLE",) * 3,
        )
        self.assertEqual(result.expanded_assertions, 49)
        self.assertEqual(result.equivalent, tuple(range(1, 8)))
        expected_per_slot = {
            slot: "COUNTEREXAMPLE" if slot == 4 else "PROVED" for slot in range(1, 8)
        }
        self.assertEqual(result.old_slot_verdicts, expected_per_slot)
        self.assertEqual(result.new_slot_verdicts, expected_per_slot)
        self.assertEqual(result.failing_slots, (4,))
        witness = result.witness
        self.assertEqual(
            (witness.edge, witness.slot, witness.actual, witness.expected), (2, 4, 0, 1)
        )
        self.assertEqual([row["reset"] for row in witness.inputs], [1, 0])
