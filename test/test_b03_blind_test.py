"""B03 specification freeze and evaluator accounting at the public seams."""

import json
from hashlib import sha256
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from template.formal import benchmark_blind_test as bench


FIXTURES = Path(__file__).resolve().parent / "data/benchmarks/b03_blind_test"


class FreezeTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name) / "bundle"
        shutil.copytree(FIXTURES, self.root)

    def change_json(self, name, change):
        path = self.root / name
        data = json.loads(path.read_text())
        change(data)
        path.write_text(json.dumps(data))

    def test_protocol_fixes_equal_budget_and_original_checkpoint_unit(self):
        protocol = bench.load_protocol(FIXTURES)
        self.assertEqual(
            protocol["arms"], ["sva", "python_basic", "python_enhanced_diag"]
        )
        self.assertEqual(protocol["scoring_unit"], "original_ck")
        self.assertEqual(
            protocol["resource_budget"],
            {
                "max_tokens_per_item": 8192,
                "timeout_ms_per_item": 120000,
            },
        )
        self.assertEqual(protocol["max_retries"], 1)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            protocol["scoring_unit"] = "assertion"
            (root / "protocol.json").write_text(json.dumps(protocol))
            with self.assertRaisesRegex(ValueError, "scoring_unit"):
                bench.load_protocol(root)

    def test_frozen_suite_has_ten_distinct_original_checkpoints_per_module(self):
        summary = bench.validate_holdout(FIXTURES)
        self.assertEqual(len(summary["items"]), 50)
        self.assertEqual(len({item["ck_id"] for item in summary["items"]}), 50)
        for module in ("BIU", "FIFO", "LsqEnqCtrl", "Dispatch", "Rename"):
            self.assertEqual(
                sum(item["module"] == module for item in summary["items"]), 10
            )
        for item in summary["items"]:
            self.assertEqual(
                set(item),
                {
                    "id",
                    "module",
                    "ck_id",
                    "category",
                    "sampling_phase",
                    "sealed_sha256",
                },
            )

    def test_calibration_ids_cannot_be_reintroduced_as_original_checkpoints(self):
        for ck_id in (
            "b01.grant",
            "b01.sq.xiangshan",
            "CK-SQ-START-ACCUM",
            "dispatch.route",
            "dispatch.issue_count",
            "rename.bypass",
            "rename.freelist_head",
            "fifo_three_phase",
            "fifo_full_replacement",
            "fifo.fifo_full_replacement",
            "public.counter.wrap",
        ):
            with self.subTest(ck_id=ck_id):
                self.change_json(
                    "sealed_holdout_vault.json",
                    lambda doc: doc["items"][10].update(ck_id=ck_id),
                )
                with self.assertRaisesRegex(ValueError, "calibration|B02|M1"):
                    bench.validate_holdout(self.root)

    def test_prompt_pack_has_only_public_material_and_rejects_injected_answers(self):
        vault = json.loads((FIXTURES / "sealed_holdout_vault.json").read_text())
        for arm in ("sva", "python_basic", "python_enhanced_diag"):
            with self.subTest(arm=arm):
                pack = bench.build_generation_prompt_pack(FIXTURES, arm)
                self.assertEqual(len(pack["items"]), 50)
                self.assertEqual(
                    set(pack["items"][0]),
                    {
                        "spec",
                        "signal_interface",
                        "sampling_and_assumptions",
                    },
                )
                self.assertTrue(
                    pack["calibration_examples"][0]["public_calibration_example"]
                )
                bench.assert_no_answer_leakage(pack, vault)
                pack["instructions"] += (
                    "\n" + vault["items"][0]["independent_reference"]
                )
                with self.assertRaisesRegex(ValueError, "leakage"):
                    bench.assert_no_answer_leakage(pack, vault)

    def test_leakage_guard_detects_negative_text_without_mutant_label(self):
        vault = json.loads((FIXTURES / "sealed_holdout_vault.json").read_text())
        pack = bench.build_generation_prompt_pack(FIXTURES, "sva")
        negative = vault["items"][0]["weak_property_negatives"][0]["description"]
        pack["instructions"] += "\n" + negative.split(":", 1)[1].strip()
        with self.assertRaisesRegex(ValueError, "leakage"):
            bench.assert_no_answer_leakage(pack, vault)

    def test_leakage_guard_rejects_nonpublic_item_fields_even_without_known_secret(
        self,
    ):
        vault = json.loads((FIXTURES / "sealed_holdout_vault.json").read_text())
        pack = bench.build_generation_prompt_pack(FIXTURES, "sva")
        pack["items"][0]["mutant_code"] = "arbitrary extra content"
        with self.assertRaisesRegex(ValueError, "leakage"):
            bench.assert_no_answer_leakage(pack, vault)

    def test_leakage_guard_rejects_unapproved_changes_inside_public_fields(self):
        vault = json.loads((FIXTURES / "sealed_holdout_vault.json").read_text())
        pack = bench.build_generation_prompt_pack(FIXTURES, "sva")
        pack["items"][0]["spec"] += " Additional unapproved hint."
        with self.assertRaisesRegex(ValueError, "leakage"):
            bench.assert_no_answer_leakage(pack, vault)

    def test_changed_public_example_cannot_change_generation_context_after_freeze(self):
        self.change_json(
            "calibration_examples.json",
            lambda doc: doc.update(methodology="Changed generation methodology."),
        )
        with self.assertRaisesRegex(ValueError, "calibration.*digest"):
            bench.build_generation_prompt_pack(self.root, "sva")

    def test_leakage_guard_rejects_unapproved_arm_context(self):
        vault = json.loads((FIXTURES / "sealed_holdout_vault.json").read_text())
        for field in ("instructions", "calibration_examples"):
            with self.subTest(field=field):
                pack = bench.build_generation_prompt_pack(FIXTURES, "sva")
                if field == "instructions":
                    pack[field] += " Additional unapproved hint."
                else:
                    pack[field][0]["solution"] += " Additional unapproved hint."
                with self.assertRaisesRegex(ValueError, "leakage"):
                    bench.assert_no_answer_leakage(pack, vault)

    def test_seal_rejects_changed_reference_even_if_summary_is_resealed(self):
        self.change_json(
            "sealed_holdout_vault.json",
            lambda doc: doc["items"][0].update(
                independent_reference="Changed reference after freeze."
            ),
        )
        with self.assertRaisesRegex(ValueError, "SHA-256 seal"):
            bench.validate_holdout(self.root)
        item = json.loads((self.root / "sealed_holdout_vault.json").read_text())[
            "items"
        ][0]
        digest = sha256(
            json.dumps(
                item, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        ).hexdigest()
        self.change_json(
            "holdout_summary.json",
            lambda doc: doc["items"][0].update(sealed_sha256=digest),
        )
        with self.assertRaisesRegex(ValueError, "frozen holdout"):
            bench.validate_holdout(self.root)

    def test_vault_rejects_incomplete_records_and_duplicate_ck(self):
        original = json.loads((FIXTURES / "sealed_holdout_vault.json").read_text())
        for change, error in (
            (
                lambda doc: doc.update(evaluation_only_isolated=False),
                "isolated holdout",
            ),
            (lambda doc: doc["items"].pop(), "ten items"),
            (
                lambda doc: doc["items"][0].update(antecedent_reachability=""),
                "reachability",
            ),
            (
                lambda doc: doc["items"][0].update(weak_property_negatives=[]),
                "negative",
            ),
            (
                lambda doc: doc["items"][0]["signal_interface"][0].update(width=0),
                "signal",
            ),
            (
                lambda doc: doc["items"][0]["sampling_and_assumptions"].update(
                    phase="unknown"
                ),
                "sampling",
            ),
            (
                lambda doc: doc["items"][1].update(ck_id=doc["items"][0]["ck_id"]),
                "Duplicate holdout ck_id",
            ),
        ):
            with self.subTest(error=error):
                (self.root / "sealed_holdout_vault.json").write_text(
                    json.dumps(original)
                )
                self.change_json("sealed_holdout_vault.json", change)
                with self.assertRaisesRegex(ValueError, error):
                    bench.validate_holdout(self.root)

    def test_summary_rejects_private_fields(self):
        self.change_json(
            "holdout_summary.json",
            lambda doc: doc["items"][0].update(independent_reference="private"),
        )
        with self.assertRaisesRegex(ValueError, "summary item"):
            bench.validate_holdout(self.root)


class ScoringTest(unittest.TestCase):
    def submissions(self, arm):
        protocol = bench.load_protocol(FIXTURES)
        summary = bench.validate_holdout(FIXTURES)

        def digest(data):
            return sha256(
                json.dumps(
                    data, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ).encode()
            ).hexdigest()

        rows = []
        for index, item in enumerate(summary["items"]):
            attempts = [
                dict(
                    syntax_valid=index >= 10,
                    tokens=100,
                    wall_ms=20,
                    input_tokens=1000,
                    tools=["syntax_check"],
                )
            ]
            if index < 10:
                attempts.append(
                    dict(
                        syntax_valid=True,
                        tokens=50,
                        wall_ms=10,
                        input_tokens=1200,
                        tools=[],
                    )
                )
            rows.append(
                dict(
                    ck_id=item["ck_id"],
                    attempts=attempts,
                    semantic_pass=index < 35,
                    antecedent_reached=index < 40,
                    nontrivial=index >= 10,
                    negative_results={"negative_1": index >= 25},
                )
            )
        return dict(
            arm=arm,
            model=protocol["model"],
            protocol_sha256=digest(protocol),
            holdout_sha256=digest(summary),
            items=rows,
        )

    def test_independent_metrics_use_all_original_checkpoints_and_all_attempt_resources(
        self,
    ):
        for arm in ("sva", "python_basic", "python_enhanced_diag"):
            with self.subTest(arm=arm):
                result = bench.score_blind_run(FIXTURES, arm, self.submissions(arm))
                self.assertEqual(result["first_pass_syntax_rate"], 0.8)
                self.assertEqual(result["semantic_pass_rate"], 0.7)
                self.assertEqual(result["non_vacuity_rate"], 0.6)
                self.assertEqual(result["mutant_kill_rate"], 0.5)
                self.assertEqual(
                    result["resource_usage"],
                    dict(
                        total_tokens=5500,
                        mean_tokens_per_ck=110,
                        total_wall_ms=1100,
                        total_retries=10,
                    ),
                )

    def test_comparison_requires_exactly_three_arms_on_same_freeze(self):
        reports = [
            bench.score_blind_run(FIXTURES, arm, self.submissions(arm))
            for arm in ("sva", "python_basic", "python_enhanced_diag")
        ]
        table = bench.compare_arms(reports)
        self.assertEqual(
            set(table["arms"]), {"sva", "python_basic", "python_enhanced_diag"}
        )
        self.assertEqual(table["arms"]["sva"]["semantic_pass_rate"], 0.7)
        for field in ("protocol_sha256", "holdout_sha256"):
            with self.subTest(field=field):
                changed = [*reports[:2], {**reports[2], field: "0" * 64}]
                with self.assertRaisesRegex(ValueError, field):
                    bench.compare_arms(changed)
        with self.assertRaisesRegex(ValueError, "arms"):
            bench.compare_arms(reports[:2])

    def test_rejects_missing_duplicate_and_unknown_ck_and_partial_credit(self):
        for change, error in (
            (lambda rows: rows.pop(), "Missing original CK"),
            (lambda rows: rows.append(rows[0]), "duplicate original CK"),
            (lambda rows: rows[0].update(ck_id="unknown"), "Unknown"),
            (lambda rows: rows[0].update(semantic_pass=0.5), "booleans"),
            (lambda rows: rows[0].update(negative_results={}), "negative results"),
        ):
            with self.subTest(error=error):
                run = self.submissions("sva")
                change(run["items"])
                with self.assertRaisesRegex(ValueError, error):
                    bench.score_blind_run(FIXTURES, "sva", run)

    def test_rejects_over_budget_and_forbidden_generation_tools(self):
        for change, error in (
            (lambda attempts: attempts.append(attempts[0]), "retry cap"),
            (lambda attempts: attempts[0].update(tokens=8192), "resource budget"),
            (lambda attempts: attempts[0].update(wall_ms=120000), "resource budget"),
            (lambda attempts: attempts[0].update(input_tokens=16385), "context budget"),
            (
                lambda attempts: attempts[0].update(
                    tools=["public_interface_diagnostics"]
                ),
                "Forbidden",
            ),
            (lambda attempts: attempts[0].update(tokens=-1), "resource"),
        ):
            with self.subTest(error=error):
                run = self.submissions("sva")
                change(run["items"][0]["attempts"])
                with self.assertRaisesRegex(ValueError, error):
                    bench.score_blind_run(FIXTURES, "sva", run)

    def test_rejects_unbound_run_or_unknown_arm(self):
        run = self.submissions("sva")
        with self.assertRaisesRegex(ValueError, "Unknown B03 arm"):
            bench.score_blind_run(FIXTURES, "unknown", run)
        for key, value in (
            ("arm", "python_basic"),
            ("model", {"id": "different"}),
            ("protocol_sha256", "0" * 64),
            ("holdout_sha256", "0" * 64),
        ):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, key):
                    bench.score_blind_run(FIXTURES, "sva", {**run, key: value})

    def test_comparison_rejects_three_reports_all_claiming_an_unfrozen_digest(self):
        reports = [
            bench.score_blind_run(FIXTURES, arm, self.submissions(arm))
            for arm in ("sva", "python_basic", "python_enhanced_diag")
        ]
        for key in ("protocol_sha256", "holdout_sha256"):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, key):
                    bench.compare_arms(
                        [{**report, key: "0" * 64} for report in reports]
                    )
