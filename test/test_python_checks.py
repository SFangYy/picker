"""Concrete/symbolic agreement on ports of different widths and guarded coverage."""
from pathlib import Path
import sys

import pytest

z3 = pytest.importorskip("z3")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "template/formal"))
from python_checks import cover, edge_checks
sys.path.pop(0)


def property_with_branches(request, grant):
    if request >= 2:
        assert 0 <= (grant & ~request) < 1
    else:
        cover("reached", (grant or request) + 1 == 4)


def test_symbolic_and_python_agree():
    ports = {"request": {"direction": "input"}, "grant": {"direction": "output"}}
    (_, assertion), (_, goal) = edge_checks(property_with_branches, ports)
    for request in range(4):
        for grant in range(8):
            before = {"request": z3.BitVecVal(request, 2)}
            after = {"grant": z3.BitVecVal(grant, 3)}
            try:
                property_with_branches(request, grant)
                holds = True
            except AssertionError:
                holds = False
            assert z3.is_true(z3.simplify(assertion(before, after))) == holds
            assert z3.is_true(z3.simplify(goal(before, after))) == (request < 2 and (grant or request) + 1 == 4)


def test_rejects_non_port_reference():
    def bad(request):
        assert len([request]) == 1
    (_, assertion), = edge_checks(bad, {"request": {"direction": "input"}})
    with pytest.raises(ValueError, match="unsupported Python check expression"):
        assertion({"request": z3.BitVecVal(1, 2)}, {})
