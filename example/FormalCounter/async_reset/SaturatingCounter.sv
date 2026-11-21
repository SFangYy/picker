module SaturatingCounter (
    input  logic       clk,
    input  logic       rst,
    input  logic       en,
    output logic [1:0] count
);
    always_ff @(posedge clk or posedge rst) begin
        if (rst)
            count <= 2'd0;
        else if (en)
            count <= count + 2'd1;  // Deliberate bug: wraps at 3.
    end
endmodule
