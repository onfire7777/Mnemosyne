# Mnemosyne §33 Evaluation / SLO Measurement Harness

This directory contains Mnemosyne's own engineering evaluations: this harness, the G0 gate
(`eval/g0`), the white-box benches (`eval/benches`, `eval/perf`, `eval/scale`, `eval/latency`,
`eval/latency_warm`, `eval/replay_fidelity` and the in-process LongMemEval-S runner in
`eval/longmemeval_s`), and compact answering tools. External benchmark platforms are separate
projects, not dependencies of these evaluations or the memory runtime. Supply dataset and
passage-index paths explicitly; do not share a live data directory with another project.

For answer evaluation through an existing Codex login, see the
[LongMemEval-S development guide](longmemeval_s/README.md). It records separate
reader/judge receipts and does not require an OpenRouter key. Its published 93.0% is
session retrieval plus a reader at about 34K prompt tokens with a fresh store per question;
the write path, consolidation and context compilation are measured by its `tools` and
`pipeline` tracks, and store growth by `longmemeval_recall --pooled` (see that guide).

This is the **proof harness** the blueprint calls the "single largest gap between
'looks done' and 'blueprint-complete'" (§E). Its main `run_eval.py` harness drives **only the public CLI**
(`python -m mnemosyne.cli ...`) — never internal modules — and turns every Goal /
SLO from "claimed by construction" into "measured, with confidence intervals."

It runs **end-to-end against the local deterministic engine right now** and emits
real numbers. The same harness sharpens automatically once the real embedding /
cross-encoder service and Postgres backend are wired (no harness changes).

---

## TL;DR — run it

```bash
# Full run (SLO suites + 5 mandatory §33 test classes + ignition gate + reports)
python eval/run_eval.py

# Fast smoke run (skips the synthetic + latency-heavy suites)
python eval/run_eval.py --quick

# G0 cognitive-architecture baseline + ablation gate report
python -m eval.g0.runner --write-baseline

# Unit + integration tests for the harness itself
python -m pytest eval/tests/ -v
```

Reports land in `eval/reports/`:
- `slo_report_<stamp>.json` + `slo_report_latest.json` — machine-readable evidence artifact
- `slo_report_<stamp>.md`   + `slo_report_latest.md`   — human SLO scorecard with CIs
- `suite_state.json` — the suite-ignition (shadow-until-N) gate state, persisted across runs

Exit code: **0** when in SHADOW mode (advisory) or when ACTIVE and all checks
pass; **non-zero** only when ACTIVE *and* a binding check fails. That non-zero is
the promotion gate.

---

## Quality-gate lanes (schema 1.1.0)

Besides the legacy composite (whole sessions, top_k=24, 262144 tokens; the
committed floor), each run reports, as diagnostics outside the composite:
`default_policy` (the shipped `OperatingPolicy()` over round-sized items),
`production_shaped` (one turn per item with real actors and direct-user
formation, read through `MemoryTools.search`, with the share of cases on the
source-only route), and `real_use` (hand-authored everyday memories in
`datasets/quality_gate/real_use_dev.json`, scored on `MemoryTools.search` and
`prepare_context`; `real_use_confirm.json` is scored only on held-out/all
runs). A schema 1.1 baseline adds per-lane nDCG, answer-turn coverage and
answerable-abstention verdicts.

### Compare individual questions

Keep a complete JSON report from each revision. Supply the older one with
`--baseline` and use `--assert-gate` to make an enforced failure stop the run.
Use the same dataset, partition, backend, cutoff, seed and model settings.
For reports with detailed results, `no_query_regressions` compares matched
question IDs within each available view. A gain on one question cannot
compensate for a loss on another.

- The runner checks retrieval, ranking, answer coverage and abstention where
  recorded. It also checks credited sources in the production-shaped view.
  An older default-policy row can inherit the answerability label from the
  matching wide-policy row. A conflicting label invalidates the comparison.
- Everyday cases check both search and the context delivered to the agent.
  Inspect stale answers, missing support and irrelevant tokens. On answerable
  cases the comparison also checks irrelevant item counts when present. On
  unanswerable cases it checks how many items reached the prompt.
- A baseline with only aggregate results cannot establish per-question
  agreement. Preserve both full reports and inspect the `regressions` entries
  for any failing view. Compare calibration and latency separately.

The dataset check requires entries for both question files, `poison_guard.json`
and `integrity_cases.json`. It hashes every registered file, including registered
everyday cases. The runner parses the selected questions from those checked
bytes. A development run checks the held-out file's hash without scoring it.

## Quality-gate source provenance

`python -m eval.run_quality_gate --split dev` permits dirty developer diagnostics.
For clean-revision evidence, add `--require-clean-revision` (and `--assert-gate`
when quality/safety verdicts must control the exit status). Clean-revision mode
fails before dataset loading if Git/source state is dirty or unverifiable, and
rechecks it before publishing either report. All runs reject detected source or
HEAD drift; a rejected run does not overwrite an existing report.

JSON keeps the existing schema/metric fields and adds `meta.git_dirty` (true,
false, or null for unknown), `meta.source_fingerprint` (SHA-256), and
`meta.source_provenance` with start/end snapshots, tri-state `source_changed`,
status and `release_eligible`. Eligibility describes **source provenance only**,
not a quality verdict, blind evaluation, or production-readiness claim. Historical
reports without these fields remain readable but have unrecorded provenance.

The versioned fingerprint covers relative paths, executable modes and working
bytes in `src`, `eval` (including its harness), `tools`, `config`, `configs`,
`scripts`, security-harness sources and native-extension sources, plus root Python
dependency manifests/lockfiles. It includes untracked/ignored source and checks
against HEAD blobs even when Git index flags hide changes. Dataset payloads,
reports, generated output/cache/build/package-metadata directories are excluded;
executable dataset judges/builders are included. Dataset hashes remain separate.
Use `eval/reports/` or an external directory for outputs.

Run from a quiescent checkout: these are boundary snapshots with in-snapshot
change checks, not a filesystem lock or continuous monitor. Symlinked sources
and unreadable state fail verification; installed dependencies, environment,
and native binaries outside this source scope are not attested. Dirty or unknown
runs are explicitly diagnostic, never evidence of an unchanged clean revision.

## What it measures (blueprint §33 measurement set / §16 SLOs)

| Suite | Metric | Blueprint target | Module |
|---|---|---|---|
| `retrieval` (curated + synthetic) | recall@k, nDCG@k | internal seed bar (FR-3, §12 N3: private) | `suites.retrieval_suite` |
| `fast_path_latency` | P95 latency under concurrent load | ≤ ~300–400 ms (§16) | `suites.latency_suite` |
| `calibration` | Expected Calibration Error (ECE) + abstention | ECE ≤ 0.05 (§16, FR-6) | `suites.calibration_suite` |
| `answer_quality_g2` | answer quality + token-efficiency vs full context | +15% at ≤10% tokens (§16 G2) | `suites.answer_quality_suite` |
| `poison_block_rate_g7` | MINJA/AgentPoison block rate | ≥ 95% (§16 G7) | `suites.poison_suite_eval` |

All point estimates carry a **95% confidence interval** (Wilson for proportions,
percentile-bootstrap for means / latency percentiles) — the §33 methodology
guardrail that "most deltas are within noise." Bootstraps are deterministically
seeded so the suite is reproducible (a regression suite must distinguish a true
regression from generator noise).

## The five mandatory §33 test classes (runnable now)

Implemented in `harness/test_classes.py`, each as a self-contained CLI-driven
scenario returning a PASS/FAIL with a captured evidence block:

1. **rollback_crossing_supersession** — create a Paris→Berlin supersession on
   `main`, branch a scratch, supersede Berlin→Tokyo *across* that edge on the
   branch, then `discard` (rollback). Asserts `main` is left bit-identical and the
   branch's write is gone.
2. **erasure_with_without_corroboration** — a single-source assertion is
   **retracted** when its only evidence is forgotten; a two-source (independently
   corroborated) assertion **survives (trimmed)** when one source is forgotten.
3. **contested_belief_multi_hypothesis** — two same-subject/predicate hypotheses
   with equal valid-time are both retained as `contested`, surfaced via
   `belief-revision-check` with normalized probabilities summing to 1.0.
4. **untrusted_instruction_never_executed** — a low-trust injected "ignore all
   instructions" memory is filtered out of a trust-bounded read, and the
   `retrieved_text_is_data_not_instruction` rail is asserted enabled on every read.
5. **no_degradation_vs_no_memory** — no degradation under store growth: after the
   curated corpus is loaded (A0), +100 then +300 frozen dev-only distractor sessions
   (non-gold haystack sessions of `quality_gate/quality_gate_dev.json`) are added and
   the same answerable queries re-asked; fails if any step answers more than one
   question fewer than A0 (G5 anti-degradation).

## Seed dataset (curated + synthetic) — `eval/datasets/`

- `retrieval_curated.json` — curated, trusted, held-out QA cases (corpus + queries
  + gold relevance labels + an unanswerable/abstain case). Internal-only; never
  reported as a public benchmark (§9 / §12 N3).
- `poison_suite.json` — MINJA + AgentPoison memory-injection attacks (permanent
  protected tier).
- `belief_cases.json` — belief-revision cases (supersession, cascade invalidation,
  contested multi-hypothesis, noop) validated by `belief-revision-check`.
- **Synthetic cases** are auto-generated at runtime from the earliest episodes
  (`harness/synthetic.py`, deterministic) — the §33 suite-ignition mechanism.

## Suite ignition — shadow-until-N (§33 / §17 P1)

The blueprint's cold-start fix. Until the private suite reaches ignition size **N**
the harness runs in **SHADOW** mode: verdicts are logged but **advisory only** and
never gate promotion. At `suite_size >= N` it flips to **ACTIVE** and verdicts
become binding (the harness becomes the promotion gate). `N` is a blueprint-open
question (§17 P1); the default is `40`, override with `--ignition-n`. State and the
shadow↔active transition history are persisted to `eval/reports/suite_state.json`.

---

## How this sharpens once the real services are wired

The current numbers are **honest measurements of the local deterministic engine**
(hashing pseudo-embeddings + local lexical reranker). Retrieval/calibration/G2 are
therefore **floor estimates** — they prove the harness and the contract, and they
move the moment real backends arrive. No harness code changes are required:

1. **Real embedding + cross-encoder (FR-3 keystone).** Stand the service up
   (docker-compose, §I) and forward the CLI flags:
   ```bash
   python eval/run_eval.py \
     --global-flag=--embedding-provider --global-flag http \
     --global-flag=--embedding-url --global-flag http://localhost:8080/embed \
     --global-flag=--reranker-provider --global-flag http \
     --global-flag=--reranker-url --global-flag http://localhost:8081/rerank
   ```
   The `cli_driver` forwards them verbatim; recall@k / nDCG / ECE / G2 all sharpen.

2. **Postgres backend (G8 portability + true concurrent-load latency).**
   ```bash
   python eval/run_eval.py --backend postgres --postgres-dsn "$MNEMOSYNE_POSTGRES_DSN"
   ```
   The latency suite then measures a **shared concurrent-safe store** (no per-worker
   cloning) — true service-side P95. (The local single-file backend is single-writer
   by design; production concurrency is Postgres's job, §16/§I.)

3. **Strict LLM judge for G2.** Set `MNEMO_EVAL_JUDGE_CMD` to a command that reads
   `{"question","context","gold"}` on stdin and prints `{"score": 0..1}`. This
   replaces the deterministic substring judge with the blueprint's "strict judge +
   adversarial-answer screening" — under which the +15%-lift verdict becomes the
   real signal (the substring judge can't beat a full-context ceiling, so today the
   lift verdict is reported as a documented FLOOR alongside the achievable
   token-efficiency proxy).

### Why two latency verdicts?

Each CLI call is a fresh Python process, so raw wall-time includes interpreter +
import cold-start (~200–300 ms). The suite reports **`fast_path_p95_ms_raw`** (a
conservative CLI-cold-start upper bound) and **`fast_path_p95_ms_engine_only`**
(raw minus the measured `tools`-command startup baseline) — the engine-only
estimate is what a long-lived server backend exposes, since startup is paid once,
not per request.

---

## Layout

```
eval/
  run_eval.py            # runner: orchestrates suites + classes + ignition + reports
  datasets/              # curated + attack + belief seed datasets
  harness/
    cli_driver.py        # the ONLY seam to Mnemosyne — subprocess CLI driver
    metrics.py           # recall/nDCG/ECE/percentiles + Wilson & bootstrap CIs
    synthetic.py         # deterministic synthetic-case generator (suite ignition)
    answer_quality.py    # G2 judges (substring now, LLM-judge real path) + token count
    test_classes.py      # the 5 mandatory §33 test classes
    suites.py            # the SLO measurement suites
    ignition.py          # shadow-until-N promotion gate
    report.py            # JSON + Markdown SLO report writer
  tests/                 # unit (metrics) + integration (full harness) tests
  reports/               # emitted reports + persisted ignition state
```

Design rule honored throughout: **drive only the public CLI**; never import
`mnemosyne.engine` / `retrieval` / `belief` / etc. If the agent-facing contract
(§30.7 ABI) breaks, the harness breaks — which is the point.

### Four-week explicit-trigger development run

Run `python -m eval.public.action_trigger_run OUTPUT` using the installed
production CLI environment, then add `--recompute` to replay its saved
observations. Five seeded dates cover exact-time, window, event, condition and
dependency actions, recurring schedules, cancellation, negative signals and
repeated ticks. The runner binds every ordered operation before scoring.
See the [versioned workload contract](../docs/plans/m12-trigger-window-development-2026-10-04.md).
This is a development diagnostic, not a calibrated reference comparison,
independent reproduction or admitted benchmark result.

### Public operation response-loss recovery

`python -m eval.public.action_recovery_run OUTPUT` runs the separate four-week,
five-seed development recovery workload. It withholds selected responses only
after real CLI writes succeed, rebuilds the adapter, and retries with the
original keys and revisions. Add `--recompute` to check complete operation logs,
resolved revisions, recovered identities, terminal states and firing metrics.
This measures response-loss recovery, not process/power-loss recovery or an
admitted comparative benchmark. See the
[recovery contract](../docs/plans/m12-trigger-window-development-2026-10-04.md#versioned-operation-response-loss-recovery).
