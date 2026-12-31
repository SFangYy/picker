# B03 — Frozen specification-driven LLM blind test

The bank contains 50 original specification checkpoints (CKs): ten each for
BIU, FIFO, LsqEnqCtrl, Dispatch and Rename. These are newly defined B03 CKs
with explicitly declared, abstract module interfaces. The full historical CK
archive and corresponding external RTL are unavailable in this repository.
These IDs are the original units of this bank, not claimed historical CK IDs.
The intended reference contracts and reachable stimulus notes describe the
abstract designs; they have not been validated against external RTL.

## Frozen inputs and isolation

| File | Audience |
| --- | --- |
| `protocol.json` | Evaluation coordinator: frozen model, arms, permissions, budgets and scoring |
| `holdout_summary.json` | Public metadata: identifiers, categories, phases and per-record SHA-256 |
| `calibration_examples.json` | Public worked examples on unrelated contracts |
| `sealed_holdout_vault.json` | Evaluation only: full contracts, independent oracle descriptions, reachability and distinguishing negatives |

The FIFO contracts use a four-entry diagnostic FIFO; they exclude M1's
three-phase ready transition and full simultaneous replacement check. SQ
start-pointer accumulation, B01's grant checks and B02's four minimal
checkpoints are excluded. ID guards supplement the specification review.

`template.formal.benchmark_blind_test` is an evaluation-side module. Call
`load_protocol(root)` and `validate_holdout(root)` before opening any generation
session. SHA-256 is over UTF-8 canonical JSON (sorted keys, compact separators,
no ASCII escaping). Each summary row covers the complete corresponding vault
record; the summary, protocol and calibration pack also have frozen digests.

Call `build_generation_prompt_pack(root, arm)` in the trusted evaluator. Its
`items` list follows summary order; the evaluator alone retains the mapping to
CK IDs. For each fresh generation session send only the selected item plus
`instructions` and `calibration_examples` for that arm. Never send the whole
bank as a single prompt. No model may read the repository or evaluation vault,
or receive another arm's output, private diagnostics, witnesses or verdicts.
The leakage check rejects nonpublic fields and known sealed strings; the
projection and isolated execution environment provide the actual access
boundary. A SHA-256 seal is an integrity check, not encryption. Keep the vault
and source checkout outside the generation sandbox.

Sampling uses `before_edge = O(s,i)`, `after_edge = O(s',i)` and
`next_before_edge = O(s',i')` for rising clock edges, where `s'` is the
successor state. For temporal CKs the recorded phase names the observation
phase; earlier samples supply the guard. Preserve the distinction in SVA
(preponed sampling versus explicit post-update observations) and Python.

## Scoring contract

The three arms use the same fixed model snapshot, seed, temperature, input
context allowance, total generated-token budget and total elapsed-time budget
per CK. At most one retry is allowed, using only the permitted public feedback.
The final attempt is evaluated; no selecting a better previous attempt.
Budget exhaustion and inconclusive evaluation are failures, included in the
denominator. The evaluator must independently determine all verdicts and
measure resource usage. The scorer aggregates evidence; it does not execute
model code, synthesize mutants, or prove equivalence itself.

`score_blind_run(root, arm, submissions)` takes a trusted evaluator report:

* Top-level keys: `arm`, `model` (exact protocol model object),
  `protocol_sha256`, `holdout_sha256` (canonical summary digest), and `items`.
* Exactly one item per `ck_id`, with `attempts` in chronological order,
  `semantic_pass`, `antecedent_reached`, `nontrivial`, and `negative_results`.
* Each attempt records `syntax_valid` (boolean), `tokens` (generated tokens),
  `wall_ms` (integer elapsed milliseconds including tool calls), `input_tokens`
  (whole input context), and `tools` (list of permission names).
* Final evaluation booleans come from independent reference checking and
  reachability/nontriviality checks. `negative_results` maps every sealed
  negative ID to a boolean indicating whether the final property rejects that
  distinguishing negative. Unknown/inconclusive results are `false`. Record
  timeout or syntax failure as an attempt with failure verdicts, not a missing
  CK. A run exceeding the frozen limits is invalid.

The four separate rates use denominator 50: first attempt syntax, final
semantic equivalence, final reachable and nontrivial property, and final
rejection of every negative for that CK. Multiple assertions within an
original CK earn at most one credit per metric. Summed resources include
failed attempts. `compare_arms([sva_report, basic_report, enhanced_report])`
returns aligned arm columns with all metrics and resource totals, rejecting
different protocol or holdout digests or missing/duplicate arms.

No model generation is part of this freeze. Later execution requires a trusted
evaluator implementing these oracle contracts on the declared interfaces,
and an isolated runner enforcing the model/session/tool budgets.
