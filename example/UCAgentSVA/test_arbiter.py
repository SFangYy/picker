"""Simulation test for UCAgent's examples/Formal/arbiter, using the native Picker DUT."""
from pathlib import Path
import shutil
import subprocess

import arbiter
import pytest
from arbiter import DUTarbiter


@pytest.fixture
def dut(tmp_path):
    model = DUTarbiter(coverage_filename=str(tmp_path / "arbiter.dat"))
    model.InitClock("clk")
    try:
        yield model
    finally:
        model.Finish()


def test_last_requester(dut):
    dut.rst.value = 1
    dut.request.value = 0
    dut.Step(2)
    dut.rst.value = 0
    dut.request.value = 0b100000
    dut.Step(4)
    assert dut.grant.value == 0b100000


@pytest.mark.parametrize("task", ["prove", "cover"])
def test_arbiter_sva(task, tmp_path):
    package = Path(arbiter.__file__).parent
    if shutil.which("sby"):
        command = ["sby"]
    else:
        command = ["yowasp-sby", "--yosys", "yowasp-yosys", "--smtbmc", "yowasp-yosys-smtbmc"]
    subprocess.run(command + ["-d", str(tmp_path / task), "properties.sby", task],
                   cwd=package / "sva", check=True)
