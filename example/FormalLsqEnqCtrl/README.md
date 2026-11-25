# LsqEnqCtrl SQ start pointer

`sq_start.py` checks response slots 1–7 on the **same pre-edge sample** as the original `CK-SQ-START-ACCUM`. Slot zero has a separate checkpoint. The low six pointer bits and the two carry flags form an unsigned 8-bit value. A valid request contributes one when `fuType[17]` is set. `% 256` wraps the sum at eight bits. Other integer operations retain Python semantics. Indexed DUT paths resolve to dotted or underscore-flattened model ports. Indices and `range` bounds must be static during compilation.

On a formal package exposing the response ports and the three `sqTailPtr_*` registers, this is sufficient to run the property from pytest:

```python
from model.formal import prove
from sq_start import sq_start_ptr_accumulates_store_flow


def test_sq_start_ptr():
    prove(sq_start_ptr_accumulates_store_flow, sample="before_edge", depth=1,
          initial=lambda pins: pins["reset"] == 1, log_dir="failures")
```

The comparison driver builds independent Yosys models of the released XiangShan `e716c7658` RTL and a copy with a single changed output assignment at slot 4. It reads the original port bindings and 49 guarded assertions from the reference pytest file. For each slot it checks predicate equivalence with independent port values, proves both versions on the model, and checks that both detect the injected error. In addition to the first counterexample, it saves a two-edge witness with synchronous reset followed by one valid StoreFlow request. `results.json` and `fault/post-reset-slot-4.log` summarize the proof and the failing sample.

```sh
python compare.py LsqEnqCtrl.sv original_test_sq_start_ptr.py original_python_checks.py new_output_dir
```
