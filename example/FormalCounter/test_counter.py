import os
from pathlib import Path

from UT_SaturatingCounter import DUTSaturatingCounter
from UT_SaturatingCounter.formal import Formal, when


def reset_first(before):
    return before["rst"] == 1


def stays_saturated(before, after):
    return when(
        before["rst"] == 0,
        before["count"] == 3,
        expect=after["count"] == 3,
    )


def holds_when_disabled(before, after):
    return when(
        before["rst"] == 0,
        before["en"] == 0,
        expect=after["count"] == before["count"],
    )


def test_saturation_counterexample(tmp_path):
    result = Formal().check(stays_saturated, initial=reset_first, depth=8)
    assert result.status == "fail" and result.depth == 5, result.to_json()
    edge = result.trace[-1]
    assert edge["before"]["count"] == 3 and edge["after"]["count"] == 0
    path = Path(os.environ.get("PICKER_COUNTER_TRACE", tmp_path / "counterexample.json"))
    path.write_text(result.to_json() + "\n")
    dut = DUTSaturatingCounter()
    try:
        observed = result.replay(dut)[-1]
        # Apply the same property to the observed Verilator output.
        before = {**observed["inputs"], **observed["before"]}
        assert not stays_saturated(before, observed["after"])
    finally:
        dut.Finish()


def test_hold_is_inductive():
    result = Formal().check(holds_when_disabled, initial=reset_first,
                            depth=1, prove=True)
    assert result.status == "proved", result.to_json()


def test_short_bound():
    result = Formal().check(stays_saturated, initial=reset_first, depth=4)
    assert result.status == "bounded_pass", result.to_json()


def test_induction_failure_is_inconclusive():
    result = Formal().check(stays_saturated, initial=reset_first, depth=1, prove=True)
    assert result.status == "unknown" and not result.trace, result.to_json()


def test_contradictory_reset():
    result = Formal().check(stays_saturated, initial=reset_first,
                            assume=lambda pre: pre["rst"] == 0, depth=3)
    assert result.status == "infeasible", result.to_json()
