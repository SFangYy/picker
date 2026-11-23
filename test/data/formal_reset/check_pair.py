"""Run against either variant of the exported ResetPair package."""
import os

from ResetPair import formal


def agree_while_holding(dut):
    if not dut.rst.value and not dut.en.value:
        assert dut.first.value == dut.second.value


def test_reset_pulse(tmp_path):
    formal.prove(agree_while_holding, backend="formalmc-vdb",
                 executable=os.environ.get("FORMALMC", "FormalMC"), log_dir=tmp_path)
