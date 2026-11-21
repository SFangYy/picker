import pytest
from arbiter.formal import cover
from arbiter_api import NUM_PORTS, lane_mask

pytestmark = pytest.mark.formal
LAST_LANE = lane_mask(NUM_PORTS - 1)


def test_grant_requires_request(dut):
    request = dut.request.value
    grant = dut.grant.value
    assert (grant & request) == grant, "每个获准端口都应有请求"


def test_last_lane_reachable(dut):
    cover("最后一路获准", dut.grant.value == LAST_LANE)
