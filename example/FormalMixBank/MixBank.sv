module MixBank (
    input logic clk, rst,
    input logic capture, slot, commit, stall, publish, pick,
    input logic [7:0] data_in, mask, bias, epoch,
    output wire [7:0] word, stamp
);
    logic slot_q;
    logic [7:0] data_q, low_q, high_q, word_q, stamp_q;

    always_ff @(posedge clk) begin
        if (rst) begin
            data_q  <= 0;
            slot_q  <= 0;
            low_q   <= 0;
            high_q  <= 0;
            word_q  <= 0;
            stamp_q <= 0;
        end else begin
            if (capture) begin
                data_q <= data_in ^ mask;
                slot_q <= slot;
            end
            if (commit && !stall) begin
                if (slot_q)
                    high_q <= data_q + bias;
                else
                    low_q <= data_q ^ bias;
            end
            if (publish) begin
                if (pick)
                    word_q <= high_q;
                else
                    word_q <= low_q;
                stamp_q <= epoch;
            end
        end
    end

    assign word  = word_q;
    assign stamp = stamp_q;
endmodule
