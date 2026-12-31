import json
import unittest
from pathlib import Path

from template.formal import property_ir as prop


class PropertyTest(unittest.TestCase):
    def test_module_is_only_parsed(self):
        ir = prop.compile_property(
            "raise Exception()\ndef check(dut):\n    assert after(dut.ok)",
            {"ok": 1},
            filename="example.py",
        )
        (check,) = ir["assertions"]
        self.assertEqual(
            check["source_loc"],
            {
                "file": "example.py",
                "line": 3,
                "col": 4,
                "snippet": "assert after(dut.ok)",
            },
        )
        self.assertEqual(ir["nodes"][check["root"]]["phase"], "after_edge")

    def test_wire_contract_rejects_invalid_graphs(self):
        ir = prop.compile_property("def check(dut):\n    assert dut.ok", {"ok": 1})
        self.assertEqual(prop.from_json(prop.to_json(ir)), ir)
        for change in [
            {"schema_version": 2},
            {"fairness": [1]},
            {"default_sampling": "later"},
        ]:
            with self.assertRaises(ValueError):
                prop.validate_property_ir(dict(ir, **change))
        (node,) = ir["nodes"]
        for change in [
            {"width": 2},
            {"signed": True},
            {"phase": "later"},
            {"extra": True},
            {"args": [1]},
            {"op": "not", "args": [0], "name": None, "phase": None},
        ]:
            with self.assertRaises(ValueError):
                prop.validate_property_ir(dict(ir, nodes=[dict(node, **change)]))
        for arg, reason in [(0, "cycle"), (9, "reference")]:
            with self.assertRaisesRegex(ValueError, reason):
                prop.validate_property_ir(
                    dict(
                        ir,
                        nodes=[
                            {
                                "op": "not",
                                "width": 1,
                                "signed": False,
                                "args": [arg],
                                "source_loc": node["source_loc"],
                            }
                        ],
                    )
                )

    def test_count_priority_hold_wrap_and_fault(self):
        ir = prop.compile_property(
            """def count_step(dut):
    expected = before(dut.count)
    if dut.reset:
        expected = 0
    elif dut.en:
        expected = (expected + 1) % 256
    assert after(dut.count) == expected
    cover(next_before(dut.count) == 0)
""",
            {"count": 8, "reset": 1, "en": 1},
        )
        manifest = Path(__file__).parent / "data/formal_m1/manifest.json"
        witness = json.loads(manifest.read_text())["regressions"]["count"]["fault"]
        for old, reset, en, good, fault in [
            (73, 1, 1, 0, 0),
            (7, 0, 0, 7, 7),
            (0, 0, 1, witness["expected"], witness["actual"]),
            (255, 0, 1, 0, 1),
        ]:
            for actual, passed in [(good, True), (fault, good == fault)]:
                result = prop.evaluate_property_ir(
                    ir,
                    {
                        "before_edge": {"count": old, "reset": reset, "en": en},
                        "after_edge": {"count": actual},
                        "next_before_edge": {"count": 0},
                    },
                )
                self.assertEqual(result["passed"], passed)
                self.assertEqual(result["covers"], [True])
                if not passed:
                    self.assertEqual(result["failures"][0]["source_loc"]["line"], 7)

    def test_indexed_prefixes_share_a_flat_batch(self):
        def prefix(dut):
            total = 0
            for i in range(1024):
                total += dut.data[i]
                assert total == dut.prefix[i]

        signals = {
            f"{name}[{i}]": 16 for i in range(1024) for name in ("data", "prefix")
        }
        ir = prop.compile_property(prefix, signals, builder=prop.PythonBatchBuilder())
        self.assertEqual(len(ir["assertions"]), 1024)
        self.assertLess(len(ir["nodes"]), 6000)
        sample = {k: 1 if k.startswith("data") else int(k[7:-1]) + 1 for k in signals}
        sample["prefix[1023]"] = 1023
        result = prop.evaluate_property_ir(
            prop.from_json(prop.to_json(ir)), {"before_edge": sample}
        )
        (failure,) = result["failures"]
        self.assertEqual(failure["slot"], 1023)

    def test_ghost_swap_and_proof_groups(self):
        ir = prop.compile_property("def check(dut):\n    assert dut.ok", {"ok": 1})
        loc = ir["nodes"][0]["source_loc"]
        ir["ghost_state"] = [
            {"name": "a", "width": 8, "signed": False, "reset_value": 3},
            {"name": "b", "width": 8, "signed": False},
        ]
        for name in ["a", "b"]:
            ir["nodes"].append(
                {
                    "op": "ghost",
                    "name": name,
                    "width": 8,
                    "signed": False,
                    "args": [],
                    "source_loc": loc,
                }
            )
        ir["ghost_update"] = {"a": 2, "b": 1}
        ir["nodes"].append(
            {"op": "eq", "width": 1, "signed": False, "args": [1, 2], "source_loc": loc}
        )
        ir["invariants"] = [{"root": 3, "source_loc": loc}]
        ir["obligations"] = [
            {"root": 0, "kind": k, "source_loc": loc}
            for k in ("init", "preservation", "safety", "reachability")
        ]
        decoded = prop.from_json(prop.to_json(ir))
        self.assertEqual(decoded, ir)
        sample = {"before_edge": {"ok": 1}}
        result = prop.evaluate_property_ir(
            decoded, sample, ghost_state={"a": 4, "b": 7}
        )
        self.assertEqual(result["ghost_update"], {"a": 7, "b": 4})
        self.assertEqual(result["invariants"], [False])
        self.assertEqual(result["assumes"], [])
        with self.assertRaises(ValueError):
            prop.evaluate_property_ir(decoded, sample, ghost_state={"a": 4})
        for update in [{"a": 2}, {"a": 0, "b": 1}]:
            with self.assertRaises(ValueError):
                prop.validate_property_ir(dict(ir, ghost_update=update))
        with self.assertRaises(ValueError):
            prop.validate_property_ir(
                dict(ir, obligations=[{"root": 0, "source_loc": loc, "kind": "prove"}])
            )

    def test_guarded_bitvector_judgments(self):
        ir = prop.compile_property(
            """def check(dut):
    mask = (dut.x ^ 3) & 7
    if dut.en and not dut.reset:
        assert (mask | 1) >= 3 and (dut.x - 1) != 0
        cover(dut.x < 4 or dut.x > 10)
    else:
        assert ~dut.x == 0
""",
            {"x": 8, "en": 1, "reset": 1},
        )
        for x, en, reset, passed, covered in [
            (0, 1, 0, True, True),
            (1, 1, 0, False, True),
            (255, 1, 1, True, False),
            (3, 0, 0, False, False),
        ]:
            result = prop.evaluate_property_ir(
                ir, {"before_edge": {"x": x, "en": en, "reset": reset}}
            )
            self.assertEqual((result["passed"], result["covers"]), (passed, [covered]))

    def test_rejects_unsafe_or_ambiguous_code_at_source(self):
        for statement in [
            "assert dut.missing",
            "import os",
            "print(dut.x)",
            "dut.x = 0",
            "for i in range(dut.x): assert dut.ok",
            "while dut.ok: pass",
            "assert dut.x == dut.y",
            "cover(dut.ok, mutate())",
            "assert dut.x % 5 == 2",
            "assert dut.x == 256",
            "assert dut.bad",
            "assert dut.s == dut.x",
            "assert dut.ok, mutate()",
            "assert dut.x == 1.5",
            "x = 1",
            "assert dut.x",
        ]:
            with (
                self.subTest(statement=statement),
                self.assertRaisesRegex(ValueError, "p.py:2:"),
            ):
                prop.compile_property(
                    "def check(dut):\n    " + statement,
                    {
                        "x": 8,
                        "y": 4,
                        "ok": 1,
                        "bad": {"width": 1},
                        "s": {"width": 8, "signed": True},
                    },
                    filename="p.py",
                )

    def test_schema_and_nested_metadata_fail_closed(self):
        schema = json.loads(
            Path(prop.__file__).with_name("property_ir_schema.json").read_text()
        )
        self.assertEqual(schema["properties"]["schema_version"], {"const": 1})
        ir = prop.compile_property("def check(dut):\n    assert dut.ok", {"ok": 1})
        try:
            import jsonschema
        except ImportError:
            pass
        else:
            jsonschema.validate(ir, schema)
            with self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate(dict(ir, schema_version=2), schema)
        for slot in [False, "x", {}]:
            with self.assertRaises(ValueError):
                prop.validate_property_ir(
                    dict(ir, nodes=[dict(ir["nodes"][0], slot=slot)])
                )
        with self.assertRaises(ValueError):
            prop.from_json('{"schema_version":2,' + prop.to_json(ir)[1:])

    def test_branch_bindings_and_static_arithmetic(self):
        ir = prop.compile_property(
            """def check(dut):
    if dut.en:
        x = 0
    else:
        x = dut.x
    for i in range(2):
        assert dut.data[i] == x + i
""",
            {"en": 1, "x": 8, "data[0]": 8, "data[1]": 8},
        )
        for en, first, second in [(1, 0, 1), (0, 255, 0)]:
            sample = {
                "before_edge": {"en": en, "x": 255, "data[0]": first, "data[1]": second}
            }
            self.assertTrue(prop.evaluate_property_ir(ir, sample)["passed"])
        with self.assertRaisesRegex(ValueError, "undefined"):
            prop.compile_property(
                "def check(dut):\n    if dut.ok:\n        y = dut.ok\n    assert y",
                {"ok": 1},
            )

    def test_named_inputs_signed_comparison_and_explicit_narrowing(self):
        ir = prop.compile_property(
            """def check(x, delta):
    assert before(x) % 16 == after(x) % 16
    assert delta < -1
""",
            {"x": 8, "delta": {"width": 8, "signed": True}},
        )
        sample = {"before_edge": {"x": 255, "delta": -2}, "after_edge": {"x": 15}}
        self.assertTrue(prop.evaluate_property_ir(ir, sample)["passed"])
        sample["before_edge"]["delta"] = -1
        self.assertFalse(prop.evaluate_property_ir(ir, sample)["passed"])
        with self.assertRaisesRegex(ValueError, "missing"):
            prop.evaluate_property_ir(ir, {"before_edge": sample["before_edge"]})

    def test_phase_aliases_and_shift_limits(self):
        ir = prop.compile_property(
            """def check(dut):
    old = before(dut.x)
    assert (old << 64) == 0
    assert (old >> 1) == next_before(dut.x)
    assert dut.x == 3
""",
            {"x": 64},
            default_sampling="after_edge",
        )
        sample = {
            "before_edge": {"x": 10},
            "after_edge": {"x": 3},
            "next_before_edge": {"x": 5},
        }
        self.assertTrue(prop.evaluate_property_ir(ir, sample)["passed"])
        with self.assertRaisesRegex(ValueError, "shift"):
            prop.compile_property(
                "def check(dut):\n    assert dut.x << dut.y == 1",
                {"x": {"width": 8, "signed": True}, "y": {"width": 8, "signed": True}},
            )

    def test_compiler_rejects_shadowed_helpers_and_sample_type_errors(self):
        for line in [
            "dut = dut.ok",
            "before = dut.ok",
            "for i in range(0, 1, 0): assert dut.ok",
        ]:
            with self.assertRaisesRegex(ValueError, "unsafe.py:2:"):
                prop.compile_property(
                    "def check(dut):\n    " + line + "\n    assert before(dut.ok)",
                    {"ok": 1},
                    filename="unsafe.py",
                )
        ir = prop.compile_property("def check(dut):\n    assert dut.ok", {"ok": 1})
        for value in [-1, 2, "1"]:
            with self.assertRaises(ValueError):
                prop.evaluate_property_ir(ir, {"before_edge": {"ok": value}})
