module fifo_fault (
    input  logic       clk,
    input  logic       reset,
    input  logic       enq_valid,
    input  logic [7:0] enq_data,
    input  logic       deq_ready,
    output logic       enq_ready,
    output logic       deq_valid,
    output logic [7:0] deq_data
);
    logic [1:0] count;
    logic rptr, wptr;
    logic [7:0] slot0, slot1;
    logic push, pop;

    assign enq_ready = (count < 2'd2) || deq_ready;
    assign deq_valid = count != 2'd0;
    assign deq_data = rptr ? slot1 : slot0;  // Meaningful only when valid.
    assign push = enq_valid && enq_ready;
    assign pop = deq_ready && deq_valid;

    always_ff @(posedge clk) begin
        if (reset) begin
            count <= 2'd0;
            rptr <= 1'b0;
            wptr <= 1'b0;
            slot0 <= 8'd0;
            slot1 <= 8'd0;
        end else begin
            if (push) begin
                if (wptr)
                    slot1 <= enq_data;
                else
                    slot0 <= enq_data;
                wptr <= !wptr;
            end
            if (pop && !(count == 2'd2 && push))  // Fault: stale head on full replacement.
                rptr <= !rptr;
            if (push && !pop)
                count <= count + 2'd1;
            else if (pop && !push)
                count <= count - 2'd1;
        end
    end
endmodule
