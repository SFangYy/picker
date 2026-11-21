from pathlib import Path

import pytest
from MixBank import DUTMixBank


@pytest.fixture
def dut(tmp_path):
    unit = DUTMixBank()
    unit.InitClock("clk")
    unit.SetWaveform(str(tmp_path / "run.fst"))
    yield unit
    unit.Finish()


def drive(dut, **inputs):
    for pin in ("rst", "capture", "slot", "commit", "stall", "publish", "pick",
                "data_in", "mask", "bias", "epoch"):
        signal = getattr(dut, pin)
        signal.AsFallWrite()
        signal.value = inputs.get(pin, 0)
    dut.Step()


def sample(dut):
    return int(dut.word.value), int(dut.stamp.value)


@pytest.mark.parametrize("idle", [0, 3])
def test_delayed_readback(dut, idle):
    drive(dut, rst=1)
    for _ in range(idle):
        drive(dut)
    drive(dut, capture=1, data_in=0x15, mask=0x10)
    drive(dut, commit=1)
    drive(dut, publish=1, epoch=0x31, capture=1, data_in=0x15, mask=0x12)
    drive(dut, commit=1, bias=2, capture=1, data_in=0x30, slot=1)
    drive(dut, commit=1, stall=1, bias=0x81)
    drive(dut, commit=1, bias=3, publish=1, epoch=0x42)
    drive(dut, capture=1, data_in=0x7A)
    received = sample(dut)
    drive(dut, commit=1, publish=1, pick=1, epoch=0x55)
    drive(dut)
    drive(dut)
    drive(dut)
    # Both banks store the decoded byte plus an unsigned bias.
    expected = (((0x15 ^ 0x12) + 2) & 0xff, 0x42)
    assert received == expected
