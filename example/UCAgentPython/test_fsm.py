import pytest
from FSM.formal import cover
from FSM_api import api_FSM_reset, api_FSM_set_key_state, api_FSM_step_and_check_pulse, dut


def test_key_output(dut):
    dut.fc_cover["FG-API"].mark_function("FC-PULSE", test_key_output, ["CK-PULSEIFUNC"])
    api_FSM_reset(dut)
    for pressed in [True, True, False]:
        api_FSM_set_key_state(dut, pressed)
        pulse = api_FSM_step_and_check_pulse(dut)
        if dut.key_in.value:
            assert not pulse, "按键释放时不应产生脉冲"
        else:
            cover("按键按下时产生脉冲", pulse)


@pytest.mark.formal
def test_key_output_formal(dut):
    if dut.key_in.value:
        assert not dut.pulse_out.value, "按键释放时不应产生脉冲"
    else:
        cover("按键按下时产生脉冲", dut.pulse_out.value)
