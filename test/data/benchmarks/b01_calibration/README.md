# B01 calibration fixtures

These fixtures are calibration-only. Before admitting IDs to B03, call
`template.formal.benchmark_calibration.assert_not_in_blind_test(blind_ids)`.
The guard rejects the entire `b01` namespace, including the good/fault
variants and the external archive ID.

## Run the benchmarks

Use a Picker build with the uClean formal backend. Put Picker and its HDL
tools (including Verilator and Yosys) and the uClean CLI on `PATH`. Use a
Python environment with the `uclean` and `z3-solver` packages installed. From
the Picker root:

```sh
PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s test -p test_b01_calibration.py -v
```

For individual results, import `template.formal.benchmark_calibration` and
call `run_arbiter()` or `run_sq()`, passing `"fault"` to select the fault build.
The runners export one digest-checked RTL snapshot per variant with Picker
and check both property styles over the resulting uClean WordModel in Z3.
`PROVED` requires both the reset-aligned window and a check from arbitrary
state on a non-reset edge. `COUNTEREXAMPLE` includes a reachable trace from
reset. An inconclusive solver response raises an error.

## Fixed comparison contract

`manifest.json` records source SHA-256 values and the build, reset, sampling,
cycle and check-scope contract. For separate old/new run records, use
`run_spec(load_manifest(), benchmark_id, variant)` as the record format and
pass the two records to `verify_same_source_alignment(old_run, new_run)`.
The checker compares the recorded settings; the runners also check actual
predicate equivalence in Z3 over independent symbolic pins. This catches
predicate differences even when they would be unreachable on the RTL.

| Case | Contract | Expected calibration result |
| --- | --- | --- |
| `b01.grant` | `Grant.sv` copied byte-for-byte as `grant_arbiter.sv`. Synchronous `rst=1` at edge 1, `rst=0` afterward. Check edges 2–4, with pre-edge request and post-edge grant. | Both styles prove LSB priority, grant requires request, and a nonzero request gets a one-hot grant. `BROKEN_GRANT` makes edge-2 request `32` produce grant `1` instead of `32`. A Python priority oracle checks all 64 requests at each active edge. |
| `b01.sq.mini` | Synchronous `reset=1` at edge 1, `reset=0` afterward. Check edges 2–4, all pre-edge. The three tail fields encode eight bits; valid requests with `fuType[17]` set each contribute one to the subsequent response pointers, modulo 256. | The compact loop and 49 expanded checks prove slots 1–7. `BROKEN_SQ_SLOT4` changes only slot 4 when the correct pointer is 1; both styles find expected `1`, actual `0` at edge 2. A Python oracle checks all 128 StoreFlow masks at each active edge. |

The mini RTL uses flat names for the checkpoint interface and only the
18 `fuType` bits needed to expose bit 17. Its tail advances by all seven
StoreFlows on each non-reset edge, independent of the injected response
fault. Each slot's standalone expanded checks use guards for counts 0–5
and a final guard for 6 or 7. Slot zero belongs to a separate checkpoint
and is outside the scope of this suite.

## XiangShan reference provenance

`b01.sq.xiangshan` records the external XiangShan `e716c7658` `LsqEnqCtrl`
checkpoint interface and the documented provenance of its 49 assertions.
The original assertion file is `external_unavailable_in_repo`; the verified
external SHA-256 slot is reserved for the actual external file and is `null`
in this version. `provenance_diagnostics(load_manifest())` and the SQ run
results expose this absence as a structured diagnostic. `b01.sq.mini` has
its own archive record, labeled `standalone_independent_reference`. Its
locally derived checks provide calibration evidence for that mini fixture.
