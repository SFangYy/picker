# M1 Count and FIFO regression fixtures

Copy this directory as a unit. Each `.sv` and `.fir` file is self-contained and
its basename is its top module. The good cases specify the intended behavior;
the fault cases each introduce one deliberate change:

| Fixture | Contract | Fault |
| --- | --- | --- |
| `count` | 8-bit count; synchronous active-high reset wins over enable. Otherwise enable increments modulo 256 and no enable holds. | Enable adds 2 instead of 1. |
| `fifo` | Two 8-bit entries; synchronous active-high reset empties the queue. `deq_valid = (count != 0)` has no empty bypass. `enq_ready = (count < 2) || deq_ready`. Full push+pop advances both pointers and preserves occupancy. `deq_data` is meaningful when `deq_valid` is high. | Full push+pop leaves the read pointer stale. |

## Prototype and native boundary

`manifest.json` fixes schema and fixture versions, the SHA-256 of the exact bytes
of each source, the reference tool versions, and the inputs and outcomes of the
regressions. `prototype_reference` marks the Yosys/SystemVerilog + Z3 evidence as
**reference-only**. The paired Low FIRRTL sources are inputs for a native run;
the prototype's verdicts do not certify FIRRTL lowering, native sampling,
or native proof/replay. A native consumer should verify the fixture digests,
apply the recorded conventions, and produce its own verdicts against the same
expected outcomes.

Each reference digest hashes its named top-level JSON section independently:
UTF-8, sorted keys, ASCII-escaped strings, `,` and `:` separators, and no extra
whitespace. The `sources` section contains raw-file SHA-256 values for **both**
formats. A byte change or any change to config, sampling, initial conditions,
assumptions, verdict definitions, or recorded regressions invalidates the old
reference. Updating a per-file hash does not refresh the reference. Record new
digests and outcomes only after rerunning the affected checks.

## Running the prototype

With `yosys` on `PATH` and the Python `z3-solver` package installed, run from the
Picker root:

```sh
python -m unittest discover -s test -p test_formal_m1_fixtures.py -v
```

For cross-repo use, `template/formal/m1_fixtures.py` has no Picker imports.
`load_manifest(path)` verifies the fixture folder; `Prototype(path, design)`
elaborates the selected SV in a clean temporary directory. `bounded(depth)`
checks all allowed inputs, `replay(stimulus)` checks the given input rows,
`prove(depth)` combines the bounded and inductive checks, and
`cover_count(target, depth)` checks post-edge count/occupancy. For induction
diagnostics, `inductive_step()` returns `CTI`, `UNKNOWN`, or `None` if the
step alone holds. The good Count proof checks every 8-bit current value,
including wrap and reset priority. The good FIFO proof relates the ring storage
to an ordered reference queue by an invariant and checks both the reset base
and the inductive step.

## RFC #1 shared regressions

Edge 1 asserts reset from unconstrained state. Post-reset depth `n` includes
edges 2 through `n+1`. Count assertions use `after_edge`; FIFO interface
assertions use `before_edge` and start at edge 2. Reset stays low after edge 1;
other inputs are free in symbolic reachability and fixed only during replay.

**A — FIFO sampling:** after one enqueue, edge 3 pushes a second byte with
`deq_ready=0`. The resulting `enq_ready` is `1` before edge 3 (`O(s, i)`, count
1), `0` after edge 3 with the same inputs (`O(s', i)`, count 2), and `1` before
edge 4 (`O(s', i')`, count 2, `deq_ready=1`).

**B — full replacement:** depth 3 is `BOUNDED`; the inductive step yields a
`CTI` and the overall proof attempt is `UNKNOWN`. Depth 4 yields a reachable
`COUNTEREXAMPLE`. The same five input rows are replayed against both variants:

| Edge | `reset` | `enq_valid` | `enq_data` | `deq_ready` | Operation |
| --- | ---: | ---: | ---: | ---: | --- |
| 1 | 1 | 0 | `0x00` | 0 | Reset |
| 2 | 0 | 1 | `0x11` | 0 | Push first item |
| 3 | 0 | 1 | `0x22` | 0 | Fill FIFO |
| 4 | 0 | 1 | `0x33` | 1 | Pop `0x11` and push `0x33` while full |
| 5 | 0 | 0 | `0x00` | 1 | Expected `0x22`; faulty FIFO presents `0x33` |

`BOUNDED` passes only the tested bound (or the fixed input sequence in a
replay). `PROVED` requires the base and induction. `CTI` concerns a step from
arbitrary states and carries no reachability claim. `UNKNOWN` establishes
neither proof nor reachable failure. `COUNTEREXAMPLE` has a reachable witness.
`COVERED` and `UNREACHED` describe whether the requested target was hit within
the given bound; occupancy 3 is `UNREACHED` in the frozen cover check.
