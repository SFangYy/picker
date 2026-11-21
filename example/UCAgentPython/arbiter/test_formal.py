import pytest
from arbiter_api import NUM_PORTS, lane_mask, starts_in_reset

pytestmark = pytest.mark.formal


def grant_requires_request(request, grant):
    assert (grant & request) == grant, "每个获准端口都应有请求"


def test_grant_requires_request():
    from arbiter.formal import Formal

    Formal().check_python(grant_requires_request, initial=starts_in_reset,
                          depth=NUM_PORTS, prove=True)


def test_last_lane_reachable():
    from arbiter.formal import Formal

    def last_lane_granted(before, after):
        return after["grant"] == lane_mask(NUM_PORTS - 1)

    result = Formal().cover(last_lane_granted, initial=starts_in_reset, depth=NUM_PORTS)
    assert result.status == "covered", result.to_json()
