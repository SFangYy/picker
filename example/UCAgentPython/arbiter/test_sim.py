import pytest
from arbiter_api import api_arbiter_reset, api_request_lane, lane_mask

pytestmark = pytest.mark.sim


@pytest.fixture
def dut():
    from arbiter import DUTarbiter

    model = DUTarbiter()
    try:
        model.InitClock("clk")
        model.rst.AsImmWrite()
        model.request.AsImmWrite()
        api_arbiter_reset(model)
        yield model
    finally:
        model.Finish()


def test_single_request(dut):
    assert api_request_lane(dut, lane=1) == lane_mask(1)
