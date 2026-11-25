def sq_start_ptr_accumulates_store_flow(dut):
    """Each SQ start pointer includes StoreFlow requests in all preceding slots."""
    expected = ((dut.sqTailPtr_first_flag.value << 7)
                | (dut.sqTailPtr_second_flag.value << 6)
                | dut.sqTailPtr_value.value)
    for slot in range(1, 8):
        valid = dut.io_fromRename_req[slot - 1].valid.value
        fu_type = dut.io_fromRename_req[slot - 1].bits_fuType.value
        is_store = valid and (fu_type & (1 << 17)) != 0
        expected = (expected + is_store) % 256
        first = dut.io_fromRename_respStartPtr[slot].sqIdx_first_flag.value
        second = dut.io_fromRename_respStartPtr[slot].sqIdx_second_flag.value
        value = dut.io_fromRename_respStartPtr[slot].sqIdx_value.value
        actual = (first << 7) | (second << 6) | value
        assert actual == expected
