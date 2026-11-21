module FSM_checker(input logic clk, reset, key_in, pulse_out);
    ap_released_key_quiet: assert property (@(posedge clk)
        !key_in || !pulse_out);
    cp_pressed_pulse: cover property (@(posedge clk)
        !reset && !key_in && pulse_out);
endmodule

bind FSM FSM_checker u_pulse_checks (.*);
