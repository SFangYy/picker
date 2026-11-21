import pytest


@pytest.mark.formal
def test_no_alarm(dut):
    assert dut.alarm.value == 0
