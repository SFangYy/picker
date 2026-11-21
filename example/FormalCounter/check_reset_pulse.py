"""Run with pytest against the async_reset variant of SaturatingCounter."""
import json
import os
from pathlib import Path

from UT_SaturatingCounter import DUTSaturatingCounter
from UT_SaturatingCounter.formal import Formal
from test_counter import reset_first, stays_saturated


# Reset, count once, then assert and release reset while clk stays low.
PULSE_PREFIX = [
    {"inputs": {"rst": 1}},
    {"inputs": {"rst": 0, "en": 1}},
    {"between": {"rst": 1, "en": 1}, "inputs": {"rst": 0, "en": 1}},
]


def test_wrap_after_async_reset_pulse(tmp_path):
    result = Formal().check(stays_saturated, initial=reset_first, depth=8, prefix=PULSE_PREFIX)
    assert (result.status, result.depth) == ("fail", 6), result.to_json()

    dut = DUTSaturatingCounter()
    try:
        observed = result.replay(dut)
    finally:
        dut.Finish()

    assert observed == result.trace  # Includes the first sample after asynchronous reset assertion.
    assert observed[1]["after"]["count"] == 1
    third = observed[2]
    assert third["between"]["outputs"]["count"] == 0  # rst asserted, clk still low
    assert third["before"]["count"] == 0              # rst released, clk still low
    assert third["after"]["count"] == 1               # first rising edge after release
    failing = observed[-1]
    assert not stays_saturated(failing["inputs"] | failing["before"], failing["after"])

    path = Path(os.environ.get("PICKER_PULSE_TRACE", tmp_path / "reset-pulse.json"))
    path.write_text(json.dumps({"formal": json.loads(result.to_json()), "verilator": observed}, indent=2) + "\n")
