import pytest
from arbiter import DUTarbiter
from arbiter.formal import Formal, cover


def check_grant(request, grant):
    assert (grant & request) == grant, "授权只能给提出请求的端口"
    cover("第 5 路获准", grant == 0b100000)


@pytest.fixture
def dut():
    model = DUTarbiter()
    model.InitClock("clk")
    # Drive inputs before the rising edge sampled by the register.
    model.rst.AsImmWrite()
    model.request.AsImmWrite()
    try:
        yield model
    finally:
        model.Finish()


def test_requests(dut):
    dut.rst.value = 1
    dut.request.value = 0
    dut.Step()
    dut.rst.value = 0
    for request in [0b000010, 0b000010, 0, 0b000001]:
        dut.request.value = request
        dut.Step()
        check_grant(request, dut.grant.value)


def test_requests_formal():
    Formal().check_python(check_grant, initial=lambda pins: pins["rst"] == 1,
                          depth=6, prove=True)
