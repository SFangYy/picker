# B02 — Dispatch and Rename single-target regressions

These self-contained SystemVerilog models exercise four XiangShan-inspired
behaviors. The full-scale inputs and historical raw logs are listed separately
in [`missing_materials.json`](missing_materials.json).

| Checkpoint | Sampling | Contract | Injected RTL fault |
| --- | --- | --- | --- |
| `dispatch.route` | `before_edge` | A valid uop fires only when the queue selected by its memory/ALU decode is ready. | The memory route uses ALU readiness. |
| `dispatch.issue_count` | `after_edge` (across edge) | Reset clears the issue count; a fire increments it modulo eight; a stall holds it. | Valid uops increment the counter even when stalled. |
| `rename.bypass` | `before_edge` | A valid older lane writing a matching nonzero logical destination forwards its new physical register; otherwise the younger lane uses the RAT lookup. | The forwarded and RAT values are swapped. |
| `rename.freelist_head` | `after_edge` (across edge) | Reset clears the head; an accepted nonzero destination consumes one entry modulo eight unless empty or flushed. | Flush fails to cancel allocation. |

## Rebuild and verify

Run from the repository root on Linux, with Picker, Yosys and the uClean CLI on
`PATH`, and with the uClean and Z3 bindings installed for the selected Python:

```sh
PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s test -p test_b02_dispatch_rename.py -v
```

The executable tests require those tools and are skipped when unavailable. Each
clean or faulted run stages one source file in a new temporary directory and
runs `picker export --formal-backend uclean` and its generated formal build
step, then calls `uclean_z3.verify` on that newly built package. The property IR
is identical between a clean run and its faulted run. `run_regression(bundle,
checkpoint, inject_fault=False)` returns the actual tool versions, source and
property digests, model fingerprint, and the single verdict; counterexamples
include the reset prefix. `PROVED` is the one-step combinational result after
the prefix. `BOUNDED` is the nine-cycle across-edge result after the prefix.

[`manifest.json`](manifest.json) records reference tool versions, limits, RTL
and IR digests, and typed, phase-qualified property cutpoints. Every run uses
one active-high synchronous reset edge before sampling. The verifier also
reads `reset` for that prefix and can observe output ports for witness
reporting. The wall-clock limit covers the build-and-verify subprocess group;
the memory limit is an address-space cap per process. The runner configures
one build and solver thread. A different installed tool version is reported in
the fresh result alongside the manifest's reproducible inputs.

## Audit historical evidence

`import_historical_report(bundle, report_path)` accepts a sanitized schema-v1
JSON report with `import_validation_only: true`. See
[`historical_sample.json`](historical_sample.json) for ledger examples and
[`historical_bound_all.json`](historical_bound_all.json) for distinct-count
reconciliation. Both are synthetic importer inputs.

An eligible row binds the checkpoint, RTL top instance, expanded assertion
(`assert_0`), exact RTL SHA-256, and exact compiled Property IR SHA-256. The
loader checks the RTL against the bundled bytes and the IR against the compiled
property and its live cutpoints. Totals count distinct eligible checkpoint IDs,
instance IDs, and expanded targets, respectively. A second eligible claim for
the same expansion is rejected. Excluded evidence can refer to an existing row
with `binding_ref`; the reference shares a binding, never its reset or status.

The auditor returns IDs in four independent ledgers: `unbound` (missing or
nonmatching binding), `manual_intervention` (manual edit or override),
`arbitrary_initial_state` (no declared reset prefix), and `stale_cache`
(cached artifact or historical timing). A row can appear in multiple ledgers.
No quarantined row contributes to the reconciled totals. Historical verdicts
and timings are discarded from the return value; current-result fields and
duplicate JSON keys are rejected. The audit validates binding and accounting,
and does not rerun or authenticate any historical execution.

`load_missing_materials(bundle)` checks the inventory of required materials and
their authorized acquisition routes. The exact full-scale revision,
configuration, archive reference, and checksums have not been supplied.
