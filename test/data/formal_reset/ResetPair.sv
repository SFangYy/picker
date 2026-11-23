module ResetPair (
    input wire clk, rst, en,
    output reg [1:0] first, second
);
    always @(posedge clk or posedge rst)
        if (rst) first <= 0;
        else if (en) first <= first + 1'b1;

`ifdef SYNC_SECOND
    always @(posedge clk)
`else
    always @(posedge clk or posedge rst)
`endif
        if (rst) second <= 0;
        else if (en) second <= second + 1'b1;
endmodule
