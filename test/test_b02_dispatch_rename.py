import importlib.util
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from template.formal import benchmark_regression as bench


FIXTURES = Path(__file__).resolve().parent / "data/benchmarks/b02_dispatch_rename"


class EvidenceAuditTest(unittest.TestCase):
    def import_sample(self, change):
        report = json.loads((FIXTURES / "historical_sample.json").read_text())
        change(report)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            path.write_text(json.dumps(report))
            return bench.import_historical_report(FIXTURES, path)

    def test_each_claimed_total_must_match_actual_distinct_bindings(self):
        audit = bench.import_historical_report(
            FIXTURES, FIXTURES / "historical_bound_all.json"
        )
        self.assertEqual(
            audit["totals"], {"checkpoints": 4, "instances": 2, "expanded_targets": 4}
        )
        for name in ("checkpoints", "instances", "expanded_targets"):
            with (
                self.subTest(total=name),
                self.assertRaisesRegex(
                    ValueError, rf"{name} mismatch: reported 7, bound 1"
                ),
            ):
                self.import_sample(lambda report: report["totals"].update({name: 7}))

    def test_rejects_historical_verdict_or_timing_promotion(self):
        with self.assertRaisesRegex(ValueError, "import_validation_only: true"):
            self.import_sample(
                lambda report: report.update(import_validation_only=False)
            )
        for field, value in (
            ("verdict", "PROVED"),
            ("elapsed_ms", 9),
            ("provenance", "fresh_rebuild"),
        ):
            for at_entry in (False, True):
                with (
                    self.subTest(field=field, at_entry=at_entry),
                    self.assertRaisesRegex(ValueError, field),
                ):
                    self.import_sample(
                        lambda report: (
                            report["entries"][0] if at_entry else report
                        ).update({field: value})
                    )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            sample = (FIXTURES / "historical_sample.json").read_text()
            path.write_text(
                sample.replace(
                    '"import_validation_only": true',
                    '"import_validation_only": false, "import_validation_only": true',
                )
            )
            with self.assertRaisesRegex(
                ValueError, "duplicate JSON key: import_validation_only"
            ):
                bench.import_historical_report(FIXTURES, path)

    def test_rejects_non_array_evidence_instead_of_reconciling_it_as_empty(self):
        with self.assertRaisesRegex(ValueError, "historical entries must be an array"):
            self.import_sample(
                lambda report: report.update(
                    entries={},
                    totals={"checkpoints": 0, "instances": 0, "expanded_targets": 0},
                )
            )

    def test_binding_requires_the_instance_target_and_both_artifact_digests(self):
        for field in (
            "instance",
            "expanded_target",
            "rtl_sha256",
            "property_ir_sha256",
        ):
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(
                    ValueError, "checkpoints mismatch: reported 1, bound 0"
                ),
            ):
                self.import_sample(
                    lambda report: report["entries"][0]["binding"].update(
                        {field: "wrong"}
                    )
                )

    def test_manifest_requires_each_module_and_sampling_phase_with_reset_reachability(
        self,
    ):
        with TemporaryDirectory() as directory:
            bundle = Path(directory) / "bundle"
            shutil.copytree(FIXTURES, bundle)
            path = bundle / "manifest.json"
            manifest = json.loads(path.read_text())
            rename = next(
                row
                for row in manifest["targets"]
                if row["checkpoint"] == "rename.freelist_head"
            )
            rename["execution"]["reset_cycles"] = 0
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "rename.freelist_head:.*reset"):
                bench.load_manifest(bundle)
            manifest["targets"].remove(rename)
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "missing.*Rename.*after_edge"):
                bench.load_manifest(bundle)

    def test_missing_manifest_requires_all_four_authorized_material_categories(self):
        with TemporaryDirectory() as directory:
            bundle = Path(directory)
            shutil.copyfile(
                FIXTURES / "missing_materials.json", bundle / "missing_materials.json"
            )
            self.assertEqual(
                set(bench.load_missing_materials(bundle)),
                {
                    "xiangshan_dispatch_rtl",
                    "xiangshan_rename_rtl",
                    "private_snapshots",
                    "historical_raw_logs",
                },
            )
            path = bundle / "missing_materials.json"
            manifest = json.loads(path.read_text())
            manifest["materials"] = [
                item
                for item in manifest["materials"]
                if item["id"] != "historical_raw_logs"
            ]
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(
                ValueError, "missing material.*historical_raw_logs"
            ):
                bench.load_missing_materials(bundle)

    def test_manifest_binds_dispatch_route_to_a_single_checkpoint(self):
        route = bench.load_manifest(FIXTURES)["dispatch.route"]
        self.assertEqual(
            (route["module"], route["checkpoint"], route["sampling_phase"]),
            ("Dispatch", "dispatch.route", "before_edge"),
        )

    def test_manifest_rejects_rtl_or_property_changes_without_matching_digest(self):
        with TemporaryDirectory() as directory:
            bundle = Path(directory) / "bundle"
            shutil.copytree(FIXTURES, bundle)
            manifest_path = bundle / "manifest.json"
            manifest = json.loads(manifest_path.read_text())
            route = manifest["targets"][0]
            route["property"] = route["property"].replace(
                "uop_valid & ready", "uop_valid | ready"
            )
            manifest_path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(
                ValueError, "dispatch.route: Property IR SHA-256 mismatch"
            ):
                bench.load_manifest(bundle)
            shutil.copyfile(FIXTURES / "manifest.json", manifest_path)
            rtl = bundle / "dispatch_mini.sv"
            rtl.write_bytes(rtl.read_bytes() + b"\n")
            with self.assertRaisesRegex(
                ValueError, "dispatch.route: RTL SHA-256 mismatch"
            ):
                bench.load_manifest(bundle)

    def test_reconciles_bound_claims_and_quarantines_historical_evidence(self):
        audit = bench.import_historical_report(
            FIXTURES, FIXTURES / "historical_sample.json"
        )
        self.assertEqual(
            audit,
            {
                "import_validation_only": True,
                "totals": {"checkpoints": 1, "instances": 1, "expanded_targets": 1},
                "bound": {"route-binding": "dispatch.route"},
                "ledgers": {
                    "unbound": ["private-target"],
                    "manual_intervention": ["edited-proof"],
                    "arbitrary_initial_state": ["no-reset"],
                    "stale_cache": ["cached-run", "recorded-timing"],
                },
            },
        )


@unittest.skipUnless(
    all(shutil.which(tool) for tool in ("picker", "yosys", "uclean"))
    and all(importlib.util.find_spec(lib) for lib in ("uclean", "z3")),
    "requires Picker, Yosys, uClean and Z3",
)
class FreshRegressionTest(unittest.TestCase):
    def check_target(self, checkpoint, phase, passing_verdict):
        for inject_fault, verdict in (
            (False, passing_verdict),
            (True, "COUNTEREXAMPLE"),
        ):
            with self.subTest(checkpoint=checkpoint, inject_fault=inject_fault):
                result = bench.run_regression(
                    FIXTURES, checkpoint, inject_fault=inject_fault
                )
                (target,) = result["targets"]
                self.assertEqual(
                    (
                        result["provenance"],
                        result["checkpoint"],
                        result["default_sampling"],
                        result["reset_cycles"],
                        target["verdict"],
                    ),
                    ("fresh_rebuild", checkpoint, phase, 1, verdict),
                )
                if inject_fault:
                    self.assertEqual(
                        target["observations"][0]["before_edge"]["reset"], 1
                    )

    def test_dispatch_routes_to_the_selected_ready_queue(self):
        self.check_target("dispatch.route", "before_edge", "PROVED")

    def test_dispatch_issue_count_advances_only_when_accepted(self):
        self.check_target("dispatch.issue_count", "after_edge", "BOUNDED")

    def test_rename_bypasses_an_older_lane_destination_to_a_matching_source(self):
        self.check_target("rename.bypass", "before_edge", "PROVED")

    def test_rename_freelist_head_advances_only_for_a_committed_allocation(self):
        self.check_target("rename.freelist_head", "after_edge", "BOUNDED")

    def test_fresh_export_reports_the_executed_source_property_and_tools(self):
        record = bench.load_manifest(FIXTURES)["dispatch.route"]
        clean = bench.run_regression(FIXTURES, "dispatch.route")
        fault = bench.run_regression(FIXTURES, "dispatch.route", inject_fault=True)
        self.assertEqual(clean["rtl_sha256"], record["rtl"]["sha256"])
        self.assertNotEqual(clean["rtl_sha256"], fault["rtl_sha256"])
        self.assertNotEqual(clean["model_fingerprint"], fault["model_fingerprint"])
        self.assertEqual(clean["property_digest"], fault["property_digest"])
        self.assertEqual(clean["property_digest"], record["property_ir_sha256"])
        self.assertEqual(
            set(clean["tool_versions"]), {"picker", "yosys", "uclean", "z3"}
        )
        self.assertEqual(clean["clock"], "clk")
