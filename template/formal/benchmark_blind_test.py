"""B03 frozen specification benchmark; evaluation-side entry points."""

import json
from collections import Counter
from hashlib import sha256
from pathlib import Path
import re

from . import benchmark_calibration


FIXTURES = Path(__file__).resolve().parents[2] / "test/data/benchmarks/b03_blind_test"
ARMS = ("sva", "python_basic", "python_enhanced_diag")
MODULES = ("BIU", "FIFO", "LsqEnqCtrl", "Dispatch", "Rename")
PHASES = ("before_edge", "after_edge", "next_before_edge")
PUBLIC_FIELDS = {"spec", "signal_interface", "sampling_and_assumptions"}
PRIVATE_FIELDS = {
    "independent_reference",
    "antecedent_reachability",
    "weak_property_negatives",
}
IDENTITY_FIELDS = {"id", "module", "ck_id", "category"}
B02_EXCLUDED = {
    "dispatch.route",
    "dispatch.issue_count",
    "rename.bypass",
    "rename.freelist_head",
}
M1_EXCLUDED = {"fifo_three_phase", "fifo_full_replacement"}
B01_EXCLUDED = {"ck-sq-start-accum"}
FROZEN_HOLDOUT_SHA256 = (
    "b610bb1281d86b1175a5415482a276379659edcddeecd51eaf1da0b53f20d0d2"
)
FROZEN_PROTOCOL_SHA256 = (
    "aff37a50cb41f398d8495e34d6c929b254568cc4f04d7b210c3ed26d60d475ae"
)


def _read_json(path):
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate JSON key: {key}")
            result[key] = value
        return result

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)


def load_protocol(root=FIXTURES):
    """Read the fixed B03 protocol, rejecting changed or missing settings."""
    protocol = _read_json(Path(root) / "protocol.json")
    expected = _read_json(FIXTURES / "protocol.json")
    if not isinstance(protocol, dict) or protocol.keys() != expected.keys():
        raise ValueError("Invalid protocol fields")
    for key, value in expected.items():
        if json.dumps(protocol[key], sort_keys=True) != json.dumps(
            value, sort_keys=True
        ):
            raise ValueError(f"Protocol drift: {key}")
    if _digest(protocol) != FROZEN_PROTOCOL_SHA256:
        raise ValueError("Changed frozen protocol digest")
    return protocol


def _digest(value):
    return sha256(
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


def _fields(record, expected, label):
    if not isinstance(record, dict) or record.keys() != expected:
        raise ValueError(f"Invalid {label} fields")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _rows(value, label):
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(row, dict) for row in value)
    ):
        raise ValueError(f"Invalid {label} records")
    return value


def _validate_item(item):
    _fields(item, IDENTITY_FIELDS | PUBLIC_FIELDS | PRIVATE_FIELDS, "vault item")
    if not all(
        _text(item[key])
        for key in IDENTITY_FIELDS
        | {
            "spec",
            "independent_reference",
            "antecedent_reachability",
        }
    ):
        raise ValueError(
            "Missing item identity, specification, reference or reachability"
        )
    module = item["module"]
    if module not in MODULES or not re.fullmatch(
        rf"b03\.{module.lower()}\.[a-z][a-z0-9_]*", item["id"]
    ):
        raise ValueError(f"Invalid item identity: {item['id']}")
    pins = _rows(item["signal_interface"], "signal interface")
    names = set()
    for pin in pins:
        _fields(pin, {"name", "width", "direction", "signed"}, "signal")
        if (
            not _text(pin["name"])
            or pin["name"] in names
            or type(pin["width"]) is not int
            or pin["width"] < 1
            or pin["direction"] not in ("input", "output")
            or type(pin["signed"]) is not bool
        ):
            raise ValueError("Invalid signal interface")
        names.add(pin["name"])
    sampling = item["sampling_and_assumptions"]
    _fields(sampling, {"phase", "clock", "reset", "environment"}, "sampling")
    if sampling["phase"] not in PHASES or not all(map(_text, sampling.values())):
        raise ValueError("Invalid sampling and assumptions")
    negatives = _rows(item["weak_property_negatives"], "weak property negative")
    for negative in negatives:
        _fields(negative, {"id", "description"}, "negative")
        if not all(map(_text, negative.values())):
            raise ValueError("Missing negative ID or description")
    if len({negative["id"] for negative in negatives}) != len(negatives):
        raise ValueError("Duplicate negative ID")


def _calibration_examples(root):
    pack = _read_json(root / "calibration_examples.json")
    _fields(pack, {"schema_version", "methodology", "examples"}, "calibration pack")
    if (
        type(pack["schema_version"]) is not int
        or pack["schema_version"] != 1
        or not _text(pack["methodology"])
    ):
        raise ValueError("Invalid public calibration pack")
    for example in _rows(pack["examples"], "calibration"):
        _fields(
            example,
            PUBLIC_FIELDS
            | {"id", "public_calibration_example", "worked_example", "solutions"},
            "calibration example",
        )
        if example["public_calibration_example"] is not True or not _text(
            example["id"]
        ):
            raise ValueError("Invalid public calibration example")
        _fields(example["solutions"], set(ARMS), "calibration solutions")
        if not _text(example["worked_example"]) or not all(
            map(_text, example["solutions"].values())
        ):
            raise ValueError("Invalid public calibration solution")
    if len({row["id"] for row in pack["examples"]}) != len(pack["examples"]):
        raise ValueError("Duplicate calibration IDs")
    if _digest(pack) != load_protocol(root)["calibration_sha256"]:
        raise ValueError("Changed public calibration digest")
    return pack


def _exclude_calibration(items, examples):
    ids = {item[key].lower() for item in items for key in ("id", "ck_id")}
    # Inspect both full identifiers and their unprefixed aliases.
    aliases = ids | {name.removeprefix("b03.") for name in ids}
    benchmark_calibration.assert_not_in_blind_test(aliases)
    if aliases & B01_EXCLUDED:
        raise ValueError("B01 calibration checkpoint in holdout")
    if aliases & B02_EXCLUDED:
        raise ValueError("B02 calibration checkpoint in holdout")
    if any(name.split(".")[-1] in M1_EXCLUDED for name in aliases):
        raise ValueError("M1 calibration FIFO in holdout")
    if aliases & {example["id"].lower() for example in examples}:
        raise ValueError("Public calibration checkpoint in holdout")
    if {item["spec"] for item in items} & {example["spec"] for example in examples}:
        raise ValueError("Public calibration specification in holdout")


def _load_holdout(root):
    """Load and validate a single snapshot of the evaluation bank."""
    root = Path(root)
    summary = _read_json(root / "holdout_summary.json")
    vault = _read_json(root / "sealed_holdout_vault.json")
    _fields(summary, {"schema_version", "items"}, "summary")
    _fields(vault, {"schema_version", "evaluation_only_isolated", "items"}, "vault")
    if (
        any(
            type(doc["schema_version"]) is not int or doc["schema_version"] != 1
            for doc in (summary, vault)
        )
        or vault["evaluation_only_isolated"] is not True
    ):
        raise ValueError("Invalid isolated holdout schema")
    items = _rows(vault["items"], "vault")
    calibration = _calibration_examples(root)
    examples = calibration["examples"]
    # Check identity before module naming and seal validation so a forbidden
    # checkpoint cannot hide behind a newly minted B03 record ID.
    if all(_text(item.get(key)) for item in items for key in ("id", "ck_id", "spec")):
        _exclude_calibration(items, examples)
    for item in items:
        _validate_item(item)
    if Counter(item["module"] for item in items) != dict.fromkeys(MODULES, 10):
        raise ValueError("Holdout requires ten items per module")
    for key in ("id", "ck_id", "spec"):
        if len({item[key] for item in items}) != 50:
            raise ValueError(f"Duplicate holdout {key}")
    expected = {}
    for item in items:
        expected[item["id"]] = {
            **{key: item[key] for key in IDENTITY_FIELDS},
            "sampling_phase": item["sampling_and_assumptions"]["phase"],
            "sealed_sha256": _digest(item),
        }
    for row in _rows(summary["items"], "summary"):
        _fields(
            row, IDENTITY_FIELDS | {"sampling_phase", "sealed_sha256"}, "summary item"
        )
        if not _text(row["id"]) or expected.pop(row["id"], None) != row:
            raise ValueError("Holdout SHA-256 seal or metadata mismatch")
    if expected:
        raise ValueError("Missing sealed holdout items in summary")
    if _digest(summary) != FROZEN_HOLDOUT_SHA256:
        raise ValueError("Changed frozen holdout digest")
    return summary, vault, calibration


def validate_holdout(root=FIXTURES):
    """Verify the isolated vault and its public metadata; return the summary only."""
    summary, _, _ = _load_holdout(root)
    return summary


def _check_arm(arm):
    if arm not in ARMS:
        raise ValueError("Unknown B03 arm")


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


def _public_context(protocol, calibration, arm):
    return {
        "instructions": protocol["arm_instructions"][arm]
        + " "
        + calibration["methodology"],
        "calibration_examples": [
            {
                **{key: value for key, value in example.items() if key != "solutions"},
                "solution": example["solutions"][arm],
            }
            for example in calibration["examples"]
        ],
    }


def assert_no_answer_leakage(prompt_pack, vault):
    """Reject private fields and known sealed text anywhere in public content."""
    _fields(
        prompt_pack,
        {"instructions", "calibration_examples", "items"},
        "prompt leakage boundary",
    )
    approved = {
        _digest({key: item[key] for key in PUBLIC_FIELDS}) for item in vault["items"]
    }
    for item in _rows(prompt_pack["items"], "prompt leakage boundary"):
        _fields(item, PUBLIC_FIELDS, "prompt leakage boundary")
        _fields(
            item["sampling_and_assumptions"],
            {"phase", "clock", "reset", "environment"},
            "prompt leakage boundary",
        )
        for pin in _rows(item["signal_interface"], "prompt leakage boundary"):
            _fields(
                pin, {"name", "width", "direction", "signed"}, "prompt leakage boundary"
            )
        if _digest(item) not in approved:
            raise ValueError("Answer leakage: unapproved public item content")
    for example in _rows(
        prompt_pack["calibration_examples"], "prompt leakage boundary"
    ):
        _fields(
            example,
            PUBLIC_FIELDS
            | {"id", "public_calibration_example", "worked_example", "solution"},
            "prompt leakage boundary",
        )

    def normalize(text):
        return re.sub(r"\s+", "", text).casefold()

    public = [normalize(text) for text in _strings(prompt_pack)]
    forbidden = PRIVATE_FIELDS | {
        "mutant_patch",
        "mutant_code",
        "negative_oracle",
        "evaluation_only_isolated",
    }
    secrets = {normalize(field) for field in forbidden}
    for item in vault["items"]:
        secrets.update(
            normalize(item[field])
            for field in ("independent_reference", "antecedent_reachability")
        )
        for negative in item["weak_property_negatives"]:
            secrets.add(normalize(negative["description"]))
            # Catch either the mutant label or its standalone negative oracle.
            secrets.update(
                normalize(part) for part in negative["description"].split(":", 1)
            )
    if any(secret and secret in text for secret in secrets for text in public):
        raise ValueError("Answer leakage in generation prompt pack")
    protocol = load_protocol(FIXTURES)
    calibration = _calibration_examples(FIXTURES)
    context = {
        key: prompt_pack[key] for key in ("instructions", "calibration_examples")
    }
    if not any(context == _public_context(protocol, calibration, arm) for arm in ARMS):
        raise ValueError("Answer leakage: unapproved generation context")


def build_generation_prompt_pack(root, arm):
    """Build a public-only pack on the evaluator side; dispatch one item at a time."""
    _check_arm(arm)
    root = Path(root)
    protocol = load_protocol(root)
    summary, vault, calibration = _load_holdout(root)
    by_id = {item["id"]: item for item in vault["items"]}
    pack = {
        **_public_context(protocol, calibration, arm),
        "items": [
            {key: by_id[row["id"]][key] for key in sorted(PUBLIC_FIELDS)}
            for row in summary["items"]
        ],
    }
    assert_no_answer_leakage(pack, vault)
    return pack


def _nonnegative_int(value):
    return type(value) is int and value >= 0


def _score_ck(row, item, protocol, arm):
    _fields(
        row,
        {
            "ck_id",
            "attempts",
            "semantic_pass",
            "antecedent_reached",
            "nontrivial",
            "negative_results",
        },
        "CK submission",
    )
    attempts = _rows(row["attempts"], "attempt")
    if len(attempts) > protocol["max_retries"] + 1:
        raise ValueError("CK exceeds retry cap")
    for attempt in attempts:
        _fields(
            attempt,
            {"syntax_valid", "tokens", "wall_ms", "input_tokens", "tools"},
            "attempt",
        )
        if type(attempt["syntax_valid"]) is not bool or not all(
            _nonnegative_int(attempt[key])
            for key in ("tokens", "wall_ms", "input_tokens")
        ):
            raise ValueError("Invalid attempt resource or syntax evidence")
        if (
            attempt["input_tokens"]
            > protocol["context_budget"]["max_input_tokens_per_attempt"]
        ):
            raise ValueError("CK exceeds context budget")
        if not isinstance(attempt["tools"], list) or any(
            tool not in protocol["tool_permissions"][arm] for tool in attempt["tools"]
        ):
            raise ValueError("Forbidden generation tool")
    tokens = sum(attempt["tokens"] for attempt in attempts)
    wall_ms = sum(attempt["wall_ms"] for attempt in attempts)
    budget = protocol["resource_budget"]
    if (
        tokens > budget["max_tokens_per_item"]
        or wall_ms > budget["timeout_ms_per_item"]
    ):
        raise ValueError("CK exceeds resource budget")
    negatives = row["negative_results"]
    _fields(
        negatives,
        {negative["id"] for negative in item["weak_property_negatives"]},
        "negative results",
    )
    flags = [row[key] for key in ("semantic_pass", "antecedent_reached", "nontrivial")]
    if any(type(flag) is not bool for flag in flags + list(negatives.values())):
        raise ValueError("CK verdicts must be evaluator booleans")
    if not attempts[-1]["syntax_valid"] and any(flags + list(negatives.values())):
        raise ValueError("Invalid final syntax cannot earn evaluation credit")
    return (
        attempts[0]["syntax_valid"],
        row["semantic_pass"],
        row["antecedent_reached"] and row["nontrivial"],
        all(negatives.values()),
        tokens,
        wall_ms,
        len(attempts) - 1,
    )


def score_blind_run(root, arm, submissions):
    """Aggregate trusted evaluator evidence, one final verdict per frozen CK."""
    _check_arm(arm)
    root = Path(root)
    protocol = load_protocol(root)
    summary, vault, _ = _load_holdout(root)
    binding = {
        "arm": arm,
        "model": protocol["model"],
        "protocol_sha256": _digest(protocol),
        "holdout_sha256": _digest(summary),
    }
    _fields(submissions, set(binding) | {"items"}, "run submission")
    for key, value in binding.items():
        if _digest(submissions[key]) != _digest(value):
            raise ValueError(f"Run binding mismatch: {key}")
    expected = {item["ck_id"]: item for item in vault["items"]}
    results = []
    for row in _rows(submissions["items"], "CK submission"):
        ck = row.get("ck_id")
        if not _text(ck) or ck not in expected:
            raise ValueError("Unknown or duplicate original CK")
        results.append(_score_ck(row, expected.pop(ck), protocol, arm))
    if expected:
        raise ValueError("Missing original CKs")
    syntax, semantic, non_vacuity, mutants, tokens, wall_ms, retries = map(
        sum, zip(*results)
    )
    count = len(results)
    return {
        **binding,
        "ck_count": count,
        "first_pass_syntax_rate": syntax / count,
        "semantic_pass_rate": semantic / count,
        "non_vacuity_rate": non_vacuity / count,
        "mutant_kill_rate": mutants / count,
        "resource_usage": {
            "total_tokens": tokens,
            "mean_tokens_per_ck": tokens / count,
            "total_wall_ms": wall_ms,
            "total_retries": retries,
        },
    }


def compare_arms(reports):
    """Return side-by-side metrics for three reports on the same frozen inputs."""
    reports = _rows(reports, "arm reports")
    if len(reports) != len(ARMS) or {report.get("arm") for report in reports} != set(
        ARMS
    ):
        raise ValueError("Comparison requires exactly the three B03 arms")
    binding = {}
    for key, value in (
        ("protocol_sha256", FROZEN_PROTOCOL_SHA256),
        ("holdout_sha256", FROZEN_HOLDOUT_SHA256),
    ):
        if any(report.get(key) != value for report in reports):
            raise ValueError(f"Comparison mismatch: {key}")
        binding[key] = value
    if any(report.get("ck_count") != 50 for report in reports):
        raise ValueError("Comparison requires all 50 original CKs")
    metric_fields = (
        "first_pass_syntax_rate",
        "semantic_pass_rate",
        "non_vacuity_rate",
        "mutant_kill_rate",
        "resource_usage",
    )
    return {
        **binding,
        "ck_count": 50,
        "arms": {
            report["arm"]: {key: report[key] for key in metric_fields}
            for report in reports
        },
    }
