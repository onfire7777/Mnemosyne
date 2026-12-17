# Latency evaluation

This directory contains local latency diagnostics and synthetic concurrency
receipts. These runs do not establish a memory-accuracy score or a leaderboard
rank. Keep the command, environment, backend, errors, and report together when
comparing results.

## Warm service diagnostic

[`bench.py`](bench.py) loads the curated retrieval corpus from
[`retrieval_curated.json`](../datasets/retrieval_curated.json), builds a warm
`MemoryTools` instance and temporary local store per client, and starts or reuses
one embedding service. Construction, corpus capture, and service startup are
recorded separately from the measured requests. Defaults are eight clients and
25 queries per client.

Run from the repository root with the evaluation environment and service
dependencies installed:

```sh
.venv-eval/bin/python eval/latency/bench.py --clients 8 --queries 25
.venv-eval/bin/python eval/latency/bench.py --force-fallback --clients 2 --queries 4
.venv-eval/bin/python eval/latency/bench.py --reuse-service http://127.0.0.1:8000
```

The launcher prefers `.venv-eval/bin/python` for its service subprocess, falling
back to the invoking interpreter if that environment is absent. Model loading
can take time; `--model-load-timeout` defaults to 600 seconds. Inspect
`embedding_service.backend`, `is_real_model`, and the captured health response:
`--force-fallback` exercises a deterministic encoder and does not measure real
model inference. The force flag applies to a service started by this run; when
reusing a service, its existing backend controls inference.

The local backend now receives the configured retrieval adapters through the
CLI's `load_tools` / `load_engine` path. Environment-configured providers can
therefore affect capture and search, including their network calls and costs.
The separate service selected by `--reuse-service` supplies the standalone
embedding measurement; that option does not configure the engine's adapters.

| Report component | Measured operation |
| --- | --- |
| `embed_call_only` | A separate `HttpEmbeddingProvider.embed_query(query)` call to the warm service with the adapter cache disabled. |
| `engine_only` | An in-process `MemoryTools.search()` call, including any providers used by its configured adapters. |
| `fast_path_total` | The sum of those two measured durations for each sample. |

The standalone embedding result is not passed into `search()`. With an HTTP
embedding adapter configured for the engine, search can embed the query again;
the summed total then includes both calls. Treat this as a component diagnostic,
not an isolated engine CPU measurement or a direct production request trace.
Each client runs its own requests in order against a private temporary store.
Clients run concurrently and share a warm service. The runner removes the stores
on exit. This does not test concurrent writers on one database.

Inspect `n_errors` and `embedding_service.measured_successes` before comparing
percentiles. Warm-up and other clients can contribute to raw service counters.
A measured embedding must complete successfully to count. A failed embedding,
search error or empty evidence list invalidates the run. Failed samples remain in
the distribution, both P95 checks (300 and 400 ms) fail, and the CLI exits nonzero.
Returning evidence alone says nothing about relevance. Evaluate that separately
with the [quality gate](../run_quality_gate.py).

Reports include P50/P95/P99, mean/min/max, bootstrap confidence intervals for
P50/P95, attempted throughput, startup costs, service counters and errors.
The command writes timestamped JSON and Markdown under `eval/latency/reports/`
and replaces `latency_bench_latest.json` and `latency_bench_latest.md`.
`--json-only` changes stdout formatting and still writes those files.

## Synthetic concurrency receipts

[`bench_concurrent.py`](bench_concurrent.py) uses the pinned synthetic workload
defined in `bench.py`, with declared concurrency, observed overlap, in-flight
counts, and request timestamps. A receipt is invalid when those observations do
not satisfy its declaration. These are development receipts with zero model
requests, not measured production model performance.

```sh
.venv/bin/python eval/latency/bench_concurrent.py --json-only
.venv/bin/python eval/latency/bench_concurrent.py --emit-phase15-s4
```

The second command writes separate `phase15-s4-warm.json` and
`phase15-s4-concurrent.json` reports without relabeling the historical
`latency_bench_latest.json` report.

The repository tests generate these receipts in a temporary directory and check
their format, provenance, and separation. Historical benchmark receipts remain
in Mnemetric; running Mnemosyne's tests does not require copies of that archive.

## Local retrieval baseline and checks

[`perf_e2e_bench.py`](perf_e2e_bench.py) measures warm `retrieve()` calls on
deterministic synthetic corpora for local and SQLite engines, with shallow and
deep graph retrieval. It records the active native/pure kernel mode so the two
modes can be compared:

```sh
uv run --locked python eval/latency/perf_e2e_bench.py --json out-native.json
MNEMOSYNE_PURE=1 uv run --locked python eval/latency/perf_e2e_bench.py --json out-pure.json
.venv/bin/python -m pytest tests/test_latency_docs_consistency.py -q
.venv/bin/python -m pytest eval/latency/test_latency_bench.py -q
```

The latency bench tests exercise fallback-service smoke checks and receipt
contracts. Passing them verifies those contracts; it does not prove that a
deployment meets the latency thresholds.

## Prompt-path cells

The 12-document reports under `reports/` (`latency_bench_latest.json`,
`../latency_warm/reports/warm_latency_latest.md`) time short questions against a
toy corpus. They are not a measurement of the prompt path an agent waits on.
`perf_e2e_bench.py --prompt-chars` adds that path: `MemoryTools.search` (owner
bound, lean) and `MemoryTools.prepare_context` (fresh session per call) at
prompt lengths of 60, 250, 1000 and 4000 characters, one `cProfile` pass per
cell (top cumulative functions with `ncalls`, comparable across machines) and a
`scaling_ratio` of p50 at the longest prompt over p50 at the shortest:

```sh
uv run --locked python eval/latency/perf_e2e_bench.py --sizes 3000 --prompt-chars 60 250 1000 4000 --json base.json
```

`--max-scaling-ratio N` exits non-zero when any ratio exceeds `N`. It is off by
default; switch it on in the change that fixes query-support scaling. Synthetic
random-token prompts match few documents, so absolute milliseconds understate
production; gate on ratios and call counts.
