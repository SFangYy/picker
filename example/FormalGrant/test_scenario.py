import pytest


@pytest.mark.picker(modes=["sim", "formal"])
def test_grant_requires_request(dut):
    dut.reset()
    req = dut.input("request", sample=0b000010, symbolic=True)
    dut.request.value = req
    dut.Step()

    dut.expect((dut.grant.value & ~req) == 0, name="grant_requires_request")
    dut.cover(dut.grant.value == 0b100000, name="lane_5_granted")


@pytest.mark.picker(modes=["sim", "formal"])
def test_single_request_is_granted(dut):
    dut.reset()
    req = dut.input("request", sample=0b000010, symbolic=True)
    dut.assume((req != 0) & ((req & (req - 1)) == 0), name="one_hot_request")
    dut.request.value = req
    dut.Step()
    dut.assert_(dut.grant.value == req, name="single_request_is_granted")
