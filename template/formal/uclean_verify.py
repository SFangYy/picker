"""Engine-selecting entrypoint for property-free uClean DUT packages.

Switches between Z3 and Lean verification over the same exported package and
Property IR v1 without re-exporting or modifying the DUT package.
"""

from . import uclean_lean, uclean_z3


def verify(package, prop, *, engine="z3", **kwargs):
    """Verify ``prop`` against ``package`` using ``engine`` ('z3' or 'lean')."""
    if engine == "z3":
        return uclean_z3.verify(package, prop, engine="z3", **kwargs)
    if engine == "lean":
        return uclean_lean.verify(package, prop, engine="lean", **kwargs)
    raise ValueError(f"unknown verification engine {engine!r}; expected 'z3' or 'lean'")


def prove_induction(package, prop, *, engine="z3", **kwargs):
    """Run inductive verification against ``package`` using ``engine`` ('z3' or 'lean')."""
    if engine == "z3":
        return uclean_z3.prove_induction(package, prop, **kwargs)
    if engine == "lean":
        return uclean_lean.prove_induction(package, prop, **kwargs)
    raise ValueError(f"unknown verification engine {engine!r}; expected 'z3' or 'lean'")
