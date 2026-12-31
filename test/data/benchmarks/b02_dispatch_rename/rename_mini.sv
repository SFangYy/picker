module rename_mini (
    input  wire       clk,
    input  wire       reset,
    input  wire       older_valid,
    input  wire [1:0] older_ldst,
    input  wire [3:0] older_pdst,
    input  wire [1:0] younger_lsrc,
    input  wire [3:0] rat_psrc,
    input  wire       group_ready,
    input  wire       freelist_empty,
    input  wire       flush,
    output wire [3:0] younger_psrc,
    output reg  [2:0] freelist_head
);
    wire writes_dest = older_valid && older_ldst != 2'd0;
    wire raw = writes_dest && (older_ldst == younger_lsrc);
    assign younger_psrc = raw ? older_pdst : rat_psrc;

    // One older-lane allocation per accepted group; flush cancels the allocation.
    always @(posedge clk) begin
        if (reset)
            freelist_head <= 3'd0;
        else if (writes_dest && group_ready && !freelist_empty && !flush)
            freelist_head <= freelist_head + 3'd1;
    end
endmodule
