from e203_biu import formal


def lsu_has_priority(dut):
    lsu_valid = dut.lsu2biu_icb_cmd_valid.value
    ifu_valid = dut.ifu2biu_icb_cmd_valid.value
    lsu_ready = dut.lsu2biu_icb_cmd_ready.value
    ifu_ready = dut.ifu2biu_icb_cmd_ready.value

    if dut.rst_n.value and lsu_valid and ifu_valid and (lsu_ready or ifu_ready):
        assert lsu_ready
        assert not ifu_ready


def test_lsu_has_priority():
    formal.prove(lsu_has_priority)
