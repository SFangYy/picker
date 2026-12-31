module dispatch_mini (
    input  wire       clk,
    input  wire       reset,
    input  wire       uop_valid,
    input  wire       is_mem,
    input  wire       alu_ready,
    input  wire       mem_ready,
    output wire       fire,
    output reg  [2:0] issue_count
);
    wire alu_valid = uop_valid & ~is_mem;
    wire mem_valid = uop_valid & is_mem;
    assign fire = (alu_valid & alu_ready) | (mem_valid & mem_ready);

    always @(posedge clk) begin
        if (reset)
            issue_count <= 3'd0;
        else if (fire)
            issue_count <= issue_count + 3'd1;
    end
endmodule
