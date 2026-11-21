from FSM.formal import Formal, cover
from FSM_api import api_FSM_reset, api_FSM_set_key_state, api_FSM_step_and_check_pulse, dut


def check_key_output(key_in, pulse_out):
    if key_in:  # 1 表示按键释放
        assert not pulse_out, "按键释放时不应产生脉冲"
    else:
        cover("按键按下时产生脉冲", pulse_out)


def test_key_output(dut):
    dut.fc_cover["FG-API"].mark_function("FC-PULSE", test_key_output, ["CK-PULSEIFUNC"])
    api_FSM_reset(dut)
    for pressed in [True, True, False]:
        api_FSM_set_key_state(dut, pressed)
        pulse = api_FSM_step_and_check_pulse(dut)
        check_key_output(dut.key_in.value, pulse)


def test_key_output_formal():
    Formal().check_python(check_key_output, initial=lambda pins: pins["reset"] == 1,
                          depth=4, prove=True)
