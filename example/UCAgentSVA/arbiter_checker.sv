module arbiter_checker #(parameter NUM_PORTS = 6) (
    input logic clk, rst,
    input logic [NUM_PORTS-1:0] request, grant
);
    bit previous_edge_out_of_reset = 0;
    bit saw_reset = 0;
    always @(posedge clk) begin
        previous_edge_out_of_reset <= !rst;
        if (rst) saw_reset <= 1;
    end

    // grant is registered. SVA samples the result of the preceding rising edge.
    ap_grant_requested: assert property (@(posedge clk)
        !previous_edge_out_of_reset || ((grant & ~$past(request)) == '0));

    cp_last_lane: cover property (@(posedge clk)
        saw_reset && previous_edge_out_of_reset && grant[NUM_PORTS-1]);
endmodule

bind arbiter arbiter_checker #(.NUM_PORTS(NUM_PORTS)) u_req_grant_checks (.*);
