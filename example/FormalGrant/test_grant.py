import pytest


def drive_requests(dut):
    dut.reset()
    dut.request.value = 0b000010
    dut.Step()


def grant_requires_request(before, after):
    return (after["grant"] & ~before["request"]) == 0


def lane_5_granted(before, after):
    return after["grant"] == 0b100000


@pytest.mark.picker(modes=["sim", "formal"])
def test_grant(dut):
    dut.verify(
        driver=drive_requests,
        assertions=[grant_requires_request],
        covers=[lane_5_granted],
        initial=lambda before: before["rst"] == 1,
        depth=4,
        prove=True,
    )
