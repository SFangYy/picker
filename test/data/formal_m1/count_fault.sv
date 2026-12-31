module count_fault (
    input  logic       clk,
    input  logic       reset,
    input  logic       en,
    output logic [7:0] count
);
    always_ff @(posedge clk) begin
        if (reset)
            count <= 8'd0;
        else if (en)
            count <= count + 8'd2;  // Intentional fault.
    end
endmodule
