"""Public submission compiler and exported-DUT audit tests."""

import hashlib
import importlib.util
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from template.formal import property_ir, uclean_lean

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "test/data/formal_m1"
PICKER = shutil.which("picker") or ROOT / "build/bin/picker"


def count_step(dut):
    # Property IR parses this function's sampling syntax without executing it.
    expected = before(dut.count)  # noqa: F821
    if dut.reset:
        expected = 0
    elif dut.en:
        expected = (expected + 1) % 256
    assert after(dut.count) == expected  # noqa: F821


COUNT_HALF_ADDER = """def count_half_adder(dut):
    old = before(dut.count)
    expected = old
    if dut.reset:
        expected = 0
    elif dut.en:
        expected = (old ^ 1) + ((old & 1) << 1)
    assert after(dut.count) == expected
"""


FIFO_PHASES = """def fifo_phases(dut):
    if (before(dut.count) == 1 and not before(dut.reset)
        and before(dut.enq_valid) and not before(dut.deq_ready)
        and not next_before(dut.reset) and not next_before(dut.enq_valid)
        and next_before(dut.deq_ready)):
        assert before(dut.enq_ready) and not {low}(dut.enq_ready) and {high}(dut.enq_ready)
"""


class SubmissionTest(unittest.TestCase):
    def test_rejects_model_width_mismatches_before_submitting(self):
        ir = property_ir.compile_property(
            "def check(out):\n    assert out == 0", {"out": 8}
        )
        word = {"signals": {"out": {"width": 9, "signed": False}}}
        lean = {
            "inputs": [],
            "outputs": [{"name": "out", "lean_field": "«out»", "width": 9}],
        }
        with self.assertRaisesRegex(ValueError, "width or signedness mismatch.*out"):
            uclean_lean.build_submission(ir, word, lean)

    def test_comparison_signedness_and_word_operators_are_preserved(self):
        ir = property_ir.compile_property(
            """def check(s, u):
    assert s < -1 or s >= 0
    assert ~u <= 7 and (((u << 1) ^ u) & 1) != 0
    assert ((u >> 1) | 2) == -(u * 3 - 1)
""",
            {"s": {"width": 3, "signed": True}, "u": 3},
        )
        word = {"signals": ir["signals"]}
        lean = {
            "outputs": [],
            "inputs": [
                {"name": name, "lean_field": f"«{name}»", "width": 3}
                for name in ("s", "u")
            ],
        }
        expected = (
            ("BitVec.slt", "BitVec.sle", "7#3", "|||"),
            ("~~~", "BitVec.ule", "<<<", "^^^", "&&&", "!="),
            (">>>", "|||", "*", " - ", ":= -n"),
        )
        for target, fragments in enumerate(expected):
            with self.subTest(target=target):
                request = uclean_lean.build_submission(ir, word, lean, target=target)
                for fragment in fragments:
                    self.assertIn(fragment, request["statement"])

    def test_binds_a_distinct_next_input_and_extracts_successor_register(self):
        ir = property_ir.compile_property(
            """def check(count, ready, pop):
    if next_before(pop):
        assert (after(count) % 2 == 0) and next_before(ready)
""",
            {"count": 3, "ready": 1, "pop": 1},
            default_sampling="next_before_edge",
        )
        word = {
            "signals": {
                "count": {
                    "width": 3,
                    "signed": False,
                    "kind": "register",
                    "smt": {"field": {"lsb": 7}},
                    "reset": None,
                },
                "ready": {"width": 1, "signed": False},
                "pop": {"width": 1, "signed": False},
            }
        }
        lean = {
            "inputs": [{"name": "pop", "lean_field": "«pop»", "width": 1}],
            "outputs": [{"name": "ready", "lean_field": "«ready»", "width": 1}],
        }
        request = uclean_lean.build_submission(ir, word, lean)
        self.assertEqual(request["sampling"], "before_edge")
        self.assertTrue(request["statement"].startswith("∀ (i_next : Model.Inputs), "))
        self.assertIn("i_next.«pop»", request["statement"])
        self.assertIn(
            "(Model.step next i_next).2.outputs.«ready»", request["statement"]
        )
        self.assertIn("BitVec.extractLsb' 7 3 next.regs", request["statement"])

    def test_compiles_count_mux_wrap_and_held_input_sampling(self):
        ir = property_ir.compile_property(
            """def count_step(dut):
    expected = before(dut.count)
    if after(dut.reset):
        expected = 0
    elif dut.en:
        expected = (expected + 1) % 256
    assert after(dut.count) == expected
""",
            {"count": 8, "reset": 1, "en": 1},
        )
        ports = {"count": 8, "reset": 1, "en": 1}
        word = {
            "signals": {
                name: {"width": width, "signed": False} for name, width in ports.items()
            }
        }
        lean = {
            "inputs": [
                {"name": name, "lean_field": f"«{name}»", "width": ports[name]}
                for name in ("reset", "en")
            ],
            "outputs": [{"name": "count", "lean_field": "«count»", "width": 8}],
        }
        request = uclean_lean.build_submission(ir, word, lean)
        self.assertEqual(request["assumptions"], "True")
        self.assertIn("(Model.step s i).2.outputs.«count»", request["statement"])
        self.assertIn("(Model.step next i).2.outputs.«count»", request["statement"])
        self.assertIn("i.«reset»", request["statement"])
        self.assertIn("if ", request["statement"])
        self.assertIn("bv_decide", request["proof"])

    def test_resolves_rtlil_internal_register_alias_and_wire_decl(self):
        ir = property_ir.compile_property(
            "def check(dut):\n    if dut.push:\n        assert after(dut.count) == 1",
            {"push": 1, "count": 2},
        )
        word = {
            "signals": {
                "count": {"width": 2, "signed": False, "kind": "internal"},
                "push": {"width": 1, "signed": False, "kind": "internal"},
                "$cell14": {
                    "width": 2,
                    "signed": False,
                    "kind": "register",
                    "smt": {"field": {"lsb": 0}},
                    "reset": None,
                },
            }
        }
        lean = {"inputs": [], "outputs": []}
        inspected_words = {
            "count": {
                "driver": {"op": {"ref": "$cell14"}},
                "lean": {"declaration": "Model.«sig_count»"},
            },
            "push": {
                "driver": {"op": {"prim": "and"}},
                "lean": {"declaration": "Model.«sig_push»"},
            },
        }
        request = uclean_lean.build_submission(
            ir, word, lean, inspected_words=inspected_words
        )
        self.assertIn("BitVec.extractLsb' 0 2 next.regs", request["statement"])
        self.assertIn("(Model.«sig_push» s i)", request["statement"])
        self.assertIn("Model.«sig_push»", request["proof"])


@unittest.skipUnless(
    Path(PICKER).is_file()
    and all(shutil.which(tool) for tool in ("uclean", "lean", "lake"))
    and importlib.util.find_spec("uclean"),
    "requires Picker, Lean and uClean's Python bindings and CLI",
)
class AuditTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(TemporaryDirectory()))
        cls.packages = {}

    def package(self, name, extension):
        if extension == "sv" and not all(
            shutil.which(t) for t in ("yosys", "verilator")
        ):
            self.skipTest("SV export requires Yosys and Verilator")
        key = name, extension
        if key not in self.packages:
            out = self.root / f"{name}-{extension}"
            process = subprocess.run(
                [
                    PICKER,
                    "export",
                    FIXTURES / f"{name}.{extension}",
                    "--sdir",
                    ROOT / "template",
                    "--tdir",
                    out,
                    "--formal-backend",
                    "uclean",
                    "--build-threads",
                    "2",
                ],
                cwd=self.root,
                check=False,
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            self.packages[key] = out / f"UT_{name}"
        return self.packages[key]

    def test_good_count_is_audited_and_cold_rechecked_on_both_frontends(self):
        ir = property_ir.compile_property(count_step, {"count": 8, "reset": 1, "en": 1})
        digest = hashlib.sha256(property_ir.to_json(ir).encode()).hexdigest()
        for extension in ("fir", "sv"):
            with self.subTest(frontend=extension):
                package = self.package("count_good", extension)
                metadata = json.loads((package / "uclean-export.json").read_text())
                model = package / metadata["model"]
                original = {
                    p.relative_to(package): p.read_bytes()
                    for p in package.rglob("*")
                    if p.is_file()
                }
                (result,) = uclean_lean.verify(package, ir, artifact_dir=self.root)
                self.assertEqual(result["verdict"], "PROVED", result["reason"])
                self.assertEqual(result["engine"], "lean")
                self.assertEqual(result["property_digest"], digest)
                self.assertEqual(
                    result["model_fingerprint"], metadata["build_fingerprint"]
                )
                self.assertTrue(result["rechecked"])
                self.assertEqual(result["verifier"], "lean_kernel")
                self.assertFalse(result["audit_record"]["cache"])
                self.assertFalse(result["audit_record"]["search"])
                self.assertEqual(
                    json.loads(Path(result["audit_record_path"]).read_text()),
                    result["audit_record"],
                )
                self.assertEqual(
                    json.loads((model / "manifest.json").read_text())["properties"], []
                )
                self.assertEqual(
                    {
                        p.relative_to(package): p.read_bytes()
                        for p in package.rglob("*")
                        if p.is_file()
                    },
                    original,
                )

    def test_fault_count_witness_is_recomputed_and_cold_rechecked_on_both_frontends(
        self,
    ):
        step = {
            "state": 0,
            "inputs": {"reset": 0, "en": 1},
            "next_state": 2,
            "outputs": {"count": 2},
        }
        reset = {
            "state": 17,
            "inputs": {"reset": 1, "en": 1},
            "next_state": 0,
            "outputs": {"count": 0},
        }

        def fixed_trace():
            return [reset, step]

        cases = (
            (
                "fir",
                "all",
                {"witness": [step], "candidate_finder": "fixture"},
                "fixture",
                [step],
                "arbitrary_state_one_step",
            ),
            (
                "sv",
                "init",
                {"candidate_finder": fixed_trace, "reset_cycles": 1},
                "fixed_trace",
                [reset, step],
                "reset_reachable_trace",
            ),
        )
        for extension, initial, evidence, finder, trace, scope in cases:
            with self.subTest(frontend=extension):
                package = self.package("count_fault", extension)
                (result,) = uclean_lean.verify(
                    package,
                    count_step,
                    initial_scope=initial,
                    default_sampling="after_edge",
                    **evidence,
                )
                self.assertEqual(result["verdict"], "COUNTEREXAMPLE", result["reason"])
                self.assertEqual(result["witness"], trace)
                self.assertEqual(result["candidate_finder"], finder)
                self.assertEqual(result["initial_scope"], initial)
                self.assertEqual(result["sampling"], "after_edge")
                self.assertEqual(result["reachability_scope"], scope)
                self.assertEqual(result["verifier"], "lean_kernel")
                self.assertEqual(result["verification_mode"], "kernel_step_witness")
                self.assertTrue(result["rechecked"])

    def test_fifo_proves_1_0_1_and_refutes_swapped_phases_on_the_reset_trace(self):
        import uclean

        package = self.package("fifo_good", "fir")
        (correct,) = uclean_lean.verify(
            package, FIFO_PHASES.format(low="after", high="next_before")
        )
        self.assertEqual(correct["verdict"], "PROVED", correct["reason"])
        self.assertTrue(correct["rechecked"])

        metadata = json.loads((package / "uclean-export.json").read_text())
        registers = uclean.query_word_model(package / metadata["model"])["signals"]

        def packed(**values):
            return sum(
                value << registers[name]["smt"]["field"]["lsb"]
                for name, value in values.items()
            )

        stimulus = json.loads((FIXTURES / "manifest.json").read_text())["regressions"][
            "fifo_three_phase"
        ]["stimulus"]
        states = [
            0,
            0,
            packed(count=1, wptr=1, slot0=0x11),
            packed(count=2, slot0=0x11, slot1=0x22),
        ]
        trace = [
            {
                "state": states[j],
                "inputs": stimulus[j],
                "next_state": states[j + 1],
                "outputs": {
                    "enq_ready": 1,
                    "deq_valid": int(j == 2),
                    "deq_data": 0x11 if j == 2 else 0,
                },
            }
            for j in range(3)
        ]
        (swapped,) = uclean_lean.verify(
            package,
            FIFO_PHASES.format(low="next_before", high="after"),
            initial_scope="init",
            witness=trace,
            next_inputs=stimulus[3],
            reset_cycles=1,
        )
        self.assertEqual(swapped["verdict"], "COUNTEREXAMPLE", swapped["reason"])
        self.assertEqual(swapped["reachability_scope"], "reset_reachable_trace")
        self.assertTrue(swapped["rechecked"])

    def test_untrusted_or_wrong_theorems_never_produce_verified_evidence(self):
        package = self.package("count_good", "fir")
        property_source = "def check(dut):\n    assert dut.count == dut.count"
        signature = "theorem submitted : ExternalTarget := "
        bodies = {
            "wrong theorem type": "theorem submitted : True := trivial",
            "sorryAx": signature + "by sorry",
            "untrusted": "axiom untrusted : ExternalTarget\n" + signature + "untrusted",
            "native_decide": signature
            + """by
  have hn : 1 + 1 = 2 := by native_decide
  have ht : ExternalTarget := by
    unfold ExternalTarget
    intro s i _
    simp
  exact (And.intro hn ht).2
""",
        }
        for diagnostic, body in bodies.items():
            with self.subTest(diagnostic=diagnostic):
                (result,) = uclean_lean.verify(
                    package,
                    property_source,
                    proof_override="import ExternalGoal\n" + body,
                )
                self.assertEqual(result["verdict"], "UNKNOWN")
                self.assertFalse(result["rechecked"])
                self.assertIsNone(result["audit_record"])
                self.assertIn(diagnostic, result["reason"])

    def test_saved_lrat_record_is_cold_replayed_and_rejects_tampering(self):
        import uclean

        package = self.package("count_good", "fir")
        metadata = json.loads((package / "uclean-export.json").read_text())
        model = package / metadata["model"]
        (result,) = uclean_lean.verify(
            package, COUNT_HALF_ADDER, artifact_dir=self.root
        )
        self.assertEqual(result["verdict"], "PROVED", result["reason"])
        self.assertTrue(result["rechecked"])
        self.assertTrue(result["audit_record"]["lrat_replayed"])
        self.assertEqual(result["verification_mode"], "kernel_theorem_lrat_replay")
        record = Path(result["audit_record_path"])
        record.write_text(json.dumps(dict(result["audit_record"], axioms=[])))
        replay = uclean.verify_audit_record(model, result["submission_path"], record)
        self.assertEqual(replay["exit_code"], 2, replay)
        self.assertNotIn("verdict", replay)

    def test_tampered_count_witness_has_kernel_diagnostics(self):
        package = self.package("count_fault", "fir")
        step = {
            "state": 0,
            "inputs": {"reset": 0, "en": 1},
            "next_state": 2,
            "outputs": {"count": 1},
        }
        (result,) = uclean_lean.verify(
            package, count_step, witness=[step], default_sampling="after_edge"
        )
        self.assertEqual(result["verdict"], "UNKNOWN")
        self.assertIsNone(result["audit_record"])
        self.assertFalse(result["rechecked"])
        self.assertTrue(any(d["severity"] == "error" for d in result["diagnostics"]))

    def test_ir_assumptions_constrain_each_audited_assertion(self):
        package = self.package("count_good", "fir")
        ir = property_ir.compile_property(
            """def check(dut):
    assert before(dut.reset)
    assert after(dut.count) == 0
    assert before(dut.count) == 0
""",
            {"reset": 1, "count": 8},
        )
        ir["assumes"].append(ir["assertions"].pop(0))
        (after_reset, before_reset) = uclean_lean.verify(package, ir, recheck=False)
        self.assertEqual(after_reset["verdict"], "PROVED", after_reset["reason"])
        self.assertFalse(after_reset["rechecked"])
        self.assertEqual(before_reset["verdict"], "UNKNOWN")
        self.assertIn("counterexample", before_reset["reason"].lower())
