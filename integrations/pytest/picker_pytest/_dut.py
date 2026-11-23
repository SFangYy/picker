"""Locate the exported design selected by the optional pytest integration."""
from importlib import import_module
import json
from pathlib import Path

import pytest


def load_dut(config):
    name = config.getoption("picker_dut") or config.getini("picker_dut")
    if not name:
        raise pytest.UsageError("select an exported DUT with --picker-dut or picker_dut")
    package = import_module(name)
    root = Path(package.__file__).parent
    return package, root, json.loads((root / "formal-model.json").read_text())
