module Grant (
    input  logic       clk,
    input  logic       rst,
    input  logic [5:0] request,
    output logic [5:0] grant
);
    always_ff @(posedge clk) begin
        if (rst)
            grant <= '0;
`ifdef BROKEN_GRANT
        else if (request == 6'b100000)
            grant <= 6'b000001;
`endif
        else
            grant <= request & (~request + 6'd1);
    end
endmodule
