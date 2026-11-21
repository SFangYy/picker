import os
from pathlib import Path

from UT_SaturatingCounter import DUTSaturatingCounter
from UT_SaturatingCounter.formal import Formal


def reset_first(pre):
    return pre["rst"] == 1


def stays_saturated(pre, post):
    # Both concrete integers and symbolic bit-vectors support this expression.
    return (pre["rst"] == 1) | (pre["count"] != 3) | (post["count"] == 3)


def holds_when_disabled(pre, post):
    return (pre["rst"] == 1) | (pre["en"] == 1) | (post["count"] == pre["count"])


def test_saturation_counterexample(tmp_path):
    result = Formal().check("stays_saturated", stays_saturated, initial=reset_first, depth=8)
    assert result.status == "fail" and result.depth == 5, result.to_json()
    edge = result.trace[-1]
    assert edge["before"]["count"] == 3 and edge["after"]["count"] == 0
    path = Path(os.environ.get("PICKER_COUNTER_TRACE", tmp_path / "counterexample.json"))
    path.write_text(result.to_json() + "\n")
    dut = DUTSaturatingCounter()
    try:
        observed = result.replay(dut)[-1]
        # Apply the same property to the observed Verilator output.
        assert not stays_saturated(observed["inputs"] | observed["before"], observed["after"])
    finally:
        dut.Finish()


def test_hold_is_inductive():
    result = Formal().check("holds_when_disabled", holds_when_disabled, initial=reset_first,
                            depth=1, prove=True)
    assert result.status == "proved", result.to_json()


def test_short_bound():
    result = Formal().check("stays_saturated", stays_saturated, initial=reset_first, depth=4)
    assert result.status == "bounded_pass", result.to_json()


def test_induction_failure_is_inconclusive():
    result = Formal().check("stays_saturated", stays_saturated, initial=reset_first, depth=1, prove=True)
    assert result.status == "unknown" and not result.trace, result.to_json()


def test_contradictory_reset():
    result = Formal().check("stays_saturated", stays_saturated, initial=reset_first,
                            assume=lambda pre: pre["rst"] == 0, depth=3)
    assert result.status == "infeasible", result.to_json()
