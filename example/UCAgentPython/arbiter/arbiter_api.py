"""Arbiter interface conventions shared by the simulation and formal suites."""
RESET_ACTIVE = 1
NUM_PORTS = 6


def lane_mask(lane):
    if not 0 <= lane < NUM_PORTS:
        raise ValueError(f"lane must be in [0, {NUM_PORTS})")
    return 1 << lane


def starts_in_reset(pins):
    return pins["rst"] == RESET_ACTIVE


def api_arbiter_reset(dut):
    dut.rst.value = RESET_ACTIVE
    dut.request.value = 0
    dut.Step()
    dut.rst.value = 1 - RESET_ACTIVE


def api_request_lane(dut, lane, max_cycles=NUM_PORTS):
    """Hold a single request until a grant is sampled or the cycle limit expires."""
    dut.request.value = lane_mask(lane)
    for _ in range(max_cycles):
        dut.Step()
        if dut.grant.value:
            break
    return dut.grant.value
