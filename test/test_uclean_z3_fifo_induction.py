import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from template.formal import property_ir
from template.formal.fifo_reference import build_fifo_reference_ir


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "test/data/formal_m1"


class ReferenceQueueTest(unittest.TestCase):
    def test_reference_spec_round_trips_with_free_data_slots(self):
        spec = build_fifo_reference_ir()
        property_ir.validate_property_ir(spec)
        self.assertEqual(property_ir.from_json(property_ir.to_json(spec)), spec)
        self.assertEqual(
            spec["ghost_state"],
            [
                dict(name="ref_count", width=2, signed=False, reset_value=0),
                dict(name="ref_slot0", width=8, signed=False),
                dict(name="ref_slot1", width=8, signed=False),
            ],
        )

    def test_reference_queue_uses_the_old_snapshot_for_full_replacement(self):
        spec = build_fifo_reference_ir(include_invariants=False)
        ghost = dict(ref_count=0, ref_slot0=0xA5, ref_slot1=0x5A)
        for data, ready, valid, head, expected in (
            (0x11, 1, 0, 0xA5, (1, 0x11, 0x5A)),  # No empty pass-through.
            (0x22, 0, 1, 0x11, (2, 0x11, 0x22)),
            (0x44, 0, 1, 0x11, (2, 0x11, 0x22)),  # Full and stalled.
            (0x33, 1, 1, 0x11, (2, 0x22, 0x33)),
        ):
            with self.subTest(data=data):
                result = property_ir.evaluate_property_ir(
                    spec,
                    {
                        "before_edge": dict(
                            reset=0,
                            enq_valid=1,
                            enq_data=data,
                            deq_ready=ready,
                            deq_valid=valid,
                            deq_data=head,
                        )
                    },
                    ghost,
                )
                self.assertEqual(result["assertions"], [True])
                ghost = result["ghost_update"]
                self.assertEqual(
                    ghost, dict(zip(("ref_count", "ref_slot0", "ref_slot1"), expected))
                )
        stale = property_ir.evaluate_property_ir(
            spec,
            {
                "before_edge": dict(
                    reset=0,
                    enq_valid=0,
                    enq_data=0,
                    deq_ready=1,
                    deq_valid=1,
                    deq_data=0x33,
                )
            },
            ghost,
        )
        self.assertEqual(stale["assertions"], [False])

    def test_correspondence_is_an_invariant_not_an_environment_assumption(self):
        sample = {
            "before_edge": dict(
                reset=0,
                enq_valid=0,
                enq_data=0,
                deq_ready=0,
                deq_valid=1,
                deq_data=0x22,
                count=2,
                rptr=1,
                wptr=1,
                slot0=0x33,
                slot1=0x22,
            )
        }
        spec = build_fifo_reference_ir()
        ghost = dict(ref_count=2, ref_slot0=0x22, ref_slot1=0x33)
        self.assertTrue(
            all(property_ir.evaluate_property_ir(spec, sample, ghost)["invariants"])
        )
        ghost["ref_slot0"] = 0x33
        result = property_ir.evaluate_property_ir(spec, sample, ghost)
        self.assertEqual(result["assumes"], [True])
        self.assertEqual(result["invariants"].count(False), 1)
        weaker = build_fifo_reference_ir(omit_invariants=("head_correspondence",))
        self.assertTrue(
            all(property_ir.evaluate_property_ir(weaker, sample, ghost)["invariants"])
        )


@unittest.skipUnless(
    all(shutil.which(tool) for tool in ("picker", "uclean"))
    and all(importlib.util.find_spec(lib) for lib in ("z3", "uclean")),
    "requires picker, uclean and z3",
)
class FifoInductionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workspace = Path(cls.enterClassContext(TemporaryDirectory()))

    def export(self, design, ext):
        output = self.workspace / f"{design}_{ext}"
        package = output / f"UT_{design}"
        if not package.exists():
            result = subprocess.run(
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
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return package

    def test_good_fifo_proves_all_three_obligations_without_a_bound(self):
        from template.formal import uclean_z3

        spec = property_ir.from_json(property_ir.to_json(build_fifo_reference_ir()))
        for ext in ("fir", "sv"):
            with self.subTest(ext=ext):
                result = uclean_z3.prove_induction(
                    self.export("fifo_good", ext), spec, depth=0
                )
                self.assertEqual(result["verdict"], "PROVED")
                self.assertEqual(
                    {
                        name: row["verdict"]
                        for name, row in result["obligations"].items()
                    },
                    {"init": "PROVED", "preservation": "PROVED", "safety": "PROVED"},
                )
                self.assertIsNone(result["reachability"])

    def test_missing_head_invariant_exposes_a_nonreplayable_safety_cti(self):
        from template.formal import uclean_z3

        spec = build_fifo_reference_ir(omit_invariants=("head_correspondence",))
        for ext in ("fir", "sv"):
            with self.subTest(ext=ext):
                result = uclean_z3.prove_induction(
                    self.export("fifo_good", ext), spec, depth=4
                )
                self.assertEqual(result["verdict"], "UNKNOWN")
                cti = result["obligations"]["safety"]
                self.assertEqual(cti["verdict"], "CTI")
                self.assertFalse(cti["replay_eligible"])
                self.assertIsNone(result["counterexample"])
                step = cti["witness"]
                judgment = property_ir.evaluate_property_ir(
                    spec, step["observations"], step["ghost_before"]
                )
                self.assertTrue(all(judgment["invariants"]))
                self.assertTrue(all(judgment["assumes"]))
                self.assertFalse(judgment["passed"])

    def test_fault_preservation_cti_has_no_reachable_failure_through_depth_three(self):
        from template.formal import uclean_z3

        spec = build_fifo_reference_ir()
        for ext in ("fir", "sv"):
            with self.subTest(ext=ext):
                result = uclean_z3.prove_induction(
                    self.export("fifo_fault", ext), spec, depth=3
                )
                self.assertEqual(result["verdict"], "UNKNOWN")
                self.assertEqual(result["obligations"]["init"]["verdict"], "PROVED")
                self.assertEqual(result["obligations"]["safety"]["verdict"], "PROVED")
                preservation = result["obligations"]["preservation"]
                self.assertEqual(preservation["verdict"], "CTI")
                self.assertFalse(preservation["replay_eligible"])
                step = preservation["witness"]
                before = property_ir.evaluate_property_ir(
                    spec, step["observations"], step["ghost_before"]
                )
                self.assertTrue(all(before["invariants"]))
                self.assertEqual(before["ghost_update"], step["ghost_after"])
                after = step["observations"]["next_before_edge"]
                self.assertEqual(after["count"], 2)
                self.assertNotEqual(after["rptr"], after["wptr"])
                self.assertEqual(result["checked_post_reset_depth"], 3)
                self.assertEqual(result["reachability"]["verdict"], "BOUNDED")
                self.assertTrue(result["reason"])
                self.assertFalse(result["replay_eligible"])
                self.assertIsNone(result["counterexample"])

    def test_fault_first_reachable_violation_is_edge_five(self):
        from template.formal import uclean_z3

        spec = build_fifo_reference_ir()
        for ext in ("fir", "sv"):
            with self.subTest(ext=ext):
                result = uclean_z3.prove_induction(
                    self.export("fifo_fault", ext), spec, depth=4
                )
                self.assertEqual(result["verdict"], "COUNTEREXAMPLE")
                self.assertTrue(result["replay_eligible"])
                self.assertEqual(result["checked_post_reset_depth"], 4)
                witness = result["counterexample"]
                self.assertEqual(witness["edge"], 5)
                trace = witness["trace"]
                self.assertEqual([step["edge"] for step in trace], [1, 2, 3, 4, 5])
                self.assertEqual(
                    [step["inputs"]["reset"] for step in trace], [1, 0, 0, 0, 0]
                )
                self.assertEqual(trace[0]["ghost_after"]["ref_count"], 0)
                for step, following in zip(trace, trace[1:]):
                    self.assertEqual(step["next_state"], following["state"])
                    self.assertEqual(step["ghost_after"], following["ghost_before"])
                for step in trace[1:]:
                    evaluation = property_ir.evaluate_property_ir(
                        spec, step["observations"], step["ghost_before"]
                    )
                    self.assertTrue(all(evaluation["assumes"]))
                    self.assertEqual(evaluation["ghost_update"], step["ghost_after"])
                    self.assertEqual(evaluation["passed"], step["edge"] != 5)
                self.assertFalse(
                    all(
                        property_ir.evaluate_property_ir(
                            spec, trace[-1]["observations"], trace[-1]["ghost_before"]
                        )["invariants"]
                    )
                )
                self.assertNotEqual(
                    trace[-1]["expected_deq_data"], trace[-1]["actual_deq_data"]
                )

    def test_manifest_stimulus_replays_stale_head_on_both_exports(self):
        from template.formal import uclean_z3

        manifest = json.loads((FIXTURES / "manifest.json").read_text())
        demo = manifest["regressions"]["fifo_full_replacement"]
        spec = build_fifo_reference_ir()
        for ext in ("fir", "sv"):
            with self.subTest(ext=ext):
                result = uclean_z3.prove_induction(
                    self.export("fifo_fault", ext),
                    spec,
                    depth=4,
                    stimulus_prefix=demo["stimulus"],
                )
                self.assertEqual(result["verdict"], "COUNTEREXAMPLE")
                self.assertTrue(result["replay_eligible"])
                trace = result["counterexample"]["trace"]
                self.assertEqual([step["inputs"] for step in trace], demo["stimulus"])
                self.assertEqual(result["default_sampling"], "before_edge")
                self.assertEqual(
                    trace[-1]["observations"]["before_edge"],
                    {
                        **demo["stimulus"][-1],
                        "count": 2,
                        "rptr": 0,
                        "wptr": 1,
                        "slot0": 0x33,
                        "slot1": 0x22,
                        "enq_ready": 1,
                        "deq_valid": 1,
                        "deq_data": 0x33,
                    },
                )
                self.assertEqual(
                    trace[-1]["outputs"],
                    {"enq_ready": 1, "deq_valid": 1, "deq_data": 0x22},
                )
                self.assertEqual(
                    [
                        (step["expected_deq_data"], step["actual_deq_data"])
                        for step in trace[3:]
                    ],
                    [(0x11, 0x11), (0x22, 0x33)],
                )
                self.assertEqual(result, json.loads(json.dumps(result)))
                partial = uclean_z3.prove_induction(
                    self.export("fifo_fault", ext),
                    spec,
                    depth=4,
                    stimulus_prefix=demo["stimulus"][:4],
                )
                self.assertTrue(partial["replay_eligible"])
                first_failure = partial["counterexample"]["trace"][-1]
                self.assertEqual(
                    (
                        first_failure["edge"],
                        first_failure["expected_deq_data"],
                        first_failure["actual_deq_data"],
                    ),
                    (5, 0x22, 0x33),
                )

    def test_preservation_timeout_keeps_independent_verdicts_and_no_witness(self):
        import z3
        from template.formal import uclean_z3

        package = self.export("fifo_good", "fir")
        # Z3 can return unknown for one query while resolving the others.
        with (
            patch.object(
                z3.Solver,
                "check",
                side_effect=[z3.unsat, z3.unknown, z3.unsat, z3.unsat],
            ),
            patch.object(z3.Solver, "reason_unknown", return_value="timeout"),
        ):
            result = uclean_z3.prove_induction(
                package, build_fifo_reference_ir(), depth=1, timeout_ms=1
            )
        self.assertEqual(
            result["obligations"]["preservation"],
            dict(
                verdict="UNKNOWN", reason="timeout", witness=None, replay_eligible=False
            ),
        )
        self.assertEqual(result["obligations"]["init"]["verdict"], "PROVED")
        self.assertEqual(result["obligations"]["safety"]["verdict"], "PROVED")
        self.assertEqual(result["reachability"]["verdict"], "BOUNDED")
        self.assertEqual(result["verdict"], "UNKNOWN")
        self.assertIn("preservation: timeout", result["reason"])
        self.assertFalse(result["replay_eligible"])
        self.assertIsNone(result["counterexample"])

    def test_init_cannot_prove_a_zero_value_for_a_free_ghost_slot(self):
        from template.formal import uclean_z3

        spec = build_fifo_reference_ir()
        nodes = spec["nodes"]
        head = next(
            i for i, node in enumerate(nodes) if node.get("name") == "ref_slot0"
        )
        location = nodes[head]["source_loc"]
        nodes.extend(
            [
                dict(
                    op="const",
                    width=8,
                    signed=False,
                    args=[],
                    value=0,
                    source_loc=location,
                ),
                dict(
                    op="eq",
                    width=1,
                    signed=False,
                    args=[head, len(nodes)],
                    source_loc=location,
                ),
            ]
        )
        spec["invariants"].append(dict(root=len(nodes) - 1, source_loc=location))
        result = uclean_z3.prove_induction(
            self.export("fifo_good", "fir"), spec, depth=0
        )
        init = result["obligations"]["init"]
        self.assertEqual(init["verdict"], "CTI")
        self.assertEqual(init["witness"]["inputs"]["reset"], 1)
        self.assertEqual(init["witness"]["ghost_after"]["ref_count"], 0)
        self.assertNotEqual(init["witness"]["ghost_after"]["ref_slot0"], 0)
        self.assertFalse(init["replay_eligible"])
