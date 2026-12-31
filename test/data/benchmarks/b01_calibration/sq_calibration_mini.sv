// Standalone SQ pointer calibration fixture, using flattened checkpoint names.
module sq_calibration_mini (
    input  logic        clock,
    input  logic        reset,
    input  logic        io_fromRename_req_0_valid,
    input  logic [17:0] io_fromRename_req_0_bits_fuType,
    input  logic        io_fromRename_req_1_valid,
    input  logic [17:0] io_fromRename_req_1_bits_fuType,
    input  logic        io_fromRename_req_2_valid,
    input  logic [17:0] io_fromRename_req_2_bits_fuType,
    input  logic        io_fromRename_req_3_valid,
    input  logic [17:0] io_fromRename_req_3_bits_fuType,
    input  logic        io_fromRename_req_4_valid,
    input  logic [17:0] io_fromRename_req_4_bits_fuType,
    input  logic        io_fromRename_req_5_valid,
    input  logic [17:0] io_fromRename_req_5_bits_fuType,
    input  logic        io_fromRename_req_6_valid,
    input  logic [17:0] io_fromRename_req_6_bits_fuType,
    output logic        sqTailPtr_first_flag,
    output logic        sqTailPtr_second_flag,
    output logic [5:0]  sqTailPtr_value,
    output logic        io_fromRename_respStartPtr_1_sqIdx_first_flag,
    output logic        io_fromRename_respStartPtr_1_sqIdx_second_flag,
    output logic [5:0]  io_fromRename_respStartPtr_1_sqIdx_value,
    output logic        io_fromRename_respStartPtr_2_sqIdx_first_flag,
    output logic        io_fromRename_respStartPtr_2_sqIdx_second_flag,
    output logic [5:0]  io_fromRename_respStartPtr_2_sqIdx_value,
    output logic        io_fromRename_respStartPtr_3_sqIdx_first_flag,
    output logic        io_fromRename_respStartPtr_3_sqIdx_second_flag,
    output logic [5:0]  io_fromRename_respStartPtr_3_sqIdx_value,
    output logic        io_fromRename_respStartPtr_4_sqIdx_first_flag,
    output logic        io_fromRename_respStartPtr_4_sqIdx_second_flag,
    output logic [5:0]  io_fromRename_respStartPtr_4_sqIdx_value,
    output logic        io_fromRename_respStartPtr_5_sqIdx_first_flag,
    output logic        io_fromRename_respStartPtr_5_sqIdx_second_flag,
    output logic [5:0]  io_fromRename_respStartPtr_5_sqIdx_value,
    output logic        io_fromRename_respStartPtr_6_sqIdx_first_flag,
    output logic        io_fromRename_respStartPtr_6_sqIdx_second_flag,
    output logic [5:0]  io_fromRename_respStartPtr_6_sqIdx_value,
    output logic        io_fromRename_respStartPtr_7_sqIdx_first_flag,
    output logic        io_fromRename_respStartPtr_7_sqIdx_second_flag,
    output logic [5:0]  io_fromRename_respStartPtr_7_sqIdx_value
);
    logic [7:0] pointer [0:7];
    logic [7:0] response4;

    assign pointer[0] = {sqTailPtr_first_flag, sqTailPtr_second_flag, sqTailPtr_value};
    always_ff @(posedge clock) begin
        if (reset)
            {sqTailPtr_first_flag, sqTailPtr_second_flag, sqTailPtr_value} <= '0;
        else
            {sqTailPtr_first_flag, sqTailPtr_second_flag, sqTailPtr_value} <= pointer[7];
    end

`define B01_ACCUM(SLOT, REQ) \
    assign pointer[SLOT] = pointer[REQ] + \
        {7'b0, (io_fromRename_req_``REQ``_valid & io_fromRename_req_``REQ``_bits_fuType[17])};
    `B01_ACCUM(1, 0)
    `B01_ACCUM(2, 1)
    `B01_ACCUM(3, 2)
    `B01_ACCUM(4, 3)
    `B01_ACCUM(5, 4)
    `B01_ACCUM(6, 5)
    `B01_ACCUM(7, 6)
`undef B01_ACCUM

`ifdef BROKEN_SQ_SLOT4
    assign response4 = pointer[4] ^ {7'b0, (pointer[4] == 8'd1)};
`else
    assign response4 = pointer[4];
`endif

`define B01_RESPONSE(SLOT, VALUE) \
    assign {io_fromRename_respStartPtr_``SLOT``_sqIdx_first_flag, \
            io_fromRename_respStartPtr_``SLOT``_sqIdx_second_flag, \
            io_fromRename_respStartPtr_``SLOT``_sqIdx_value} = VALUE;
    `B01_RESPONSE(1, pointer[1])
    `B01_RESPONSE(2, pointer[2])
    `B01_RESPONSE(3, pointer[3])
    `B01_RESPONSE(4, response4)
    `B01_RESPONSE(5, pointer[5])
    `B01_RESPONSE(6, pointer[6])
    `B01_RESPONSE(7, pointer[7])
`undef B01_RESPONSE
endmodule
