# LongMemEval-S development evaluation

This runner ingests each question's source conversations into a fresh Mnemosyne
instance, retrieves context, and makes separate reader and judge calls. It is an
internal development evaluation. It neither connects to Mnemetric nor changes
any external leaderboard.

Download `longmemeval_s_cleaned.json` and `longmemeval_oracle.json` from the
[upstream dataset](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned)
into an explicit local directory, for example `_scratch/longmemeval/`. Retain
the dataset revision and hashes. The oracle is used for scoring coverage; its
answer labels are not included in the reader's context.

## Use an existing Codex login

With Codex CLI already installed and authenticated:

```sh
uv run --locked python -m eval.longmemeval_s.run_bench_LongMemEval \
  --data _scratch/longmemeval/longmemeval_s_cleaned.json \
  --out-dir work/longmemeval-codex \
  --run development-smoke \
  --inference-provider codex --mode passages --context sessions \
  --top-k 10 --split dev --limit 5 --workers 2
```

Specify `--codex-model` and `--codex-reasoning-effort` to record an explicit
choice supported by your Codex installation. With no model argument, the
isolated CLI runtime chooses its default; this runner ignores user config.
Codex performs inference through the signed-in account. This does not require
an OpenRouter API key, but consumes Codex account quota and is not offline
inference. Monetary cost and generation token caps are not measured or enforced.

Reader and judge calls run in separate ephemeral sessions, with tools, browser,
MCP, plugins, memory and host skill discovery disabled. Each call starts a fresh
session with its benchmark prompt and no prior conversation; normal Codex runtime
and policy instructions remain. The judge also sees the reference answer. Tool activity, invalid
structured output, failed turns and ambiguous judge verdicts fail the attempt.
Provider identity, prompt hashes, token usage when available, and elapsed time
are retained. Requested model names are not presented as resolved identities
unless the CLI explicitly reports them.

Remove `--limit` and use a new `--run` to evaluate all 100 frozen development
questions, including abstention cases. The development split is the 100 lowest
SHA-256 question-ID hashes; the other 400 questions are held out. Freeze changes
before running `--split heldout`. Do not tune against held-out answers.

## What the 93.0% receipt measures, and what it does not

The published receipt (`eval/reports/longmemeval-s-2026-11-13/RECEIPT.md`) is
session retrieval plus a strong reader: each whole haystack session was stored
as one Evidence with `engine.append_evidence` in a fresh store per question
(no capture, no memory formation, no consolidation), and the reader got the top
10 of about 50 sessions, about 34K prompt tokens per question. A partial
full-context baseline on the same reader scored within noise of it (41/45
against 42/45), so it does not show how much the memory adds over pasting the
history. Keep it as a regression check, not as the product's headline.

- It reproduces only at commit `044ddd7b` (runner sha256 prefix `c50ea4ad39b0`);
  `tools/benchmark_integrity/freeze.py verify` fails on later commits by design.
- At later commits `--mode dense` is a different pipeline with no receipted
  score: `engine.retrieve` plus a reranker, 4K round packing and a compiler
  digest inserted into the history. Dense mode turns `--context sessions` into
  `compiled`; summaries and manifests record both `context_requested` and
  `context_effective`.
- `MemoryContextCompiler.compile_memory` (`--context compiled`, `--mode
  compiler`) is a benchmark-only context packer: no production entry point
  calls it. Production compiles context with `compile_retrieved_context`.

Requirements for the next frozen, paid run (owner approval first): a
full-context baseline on the same questions, reader and judge, reported as
"memory minus full context"; and, if wanted, a judge-sensitivity range with the
official gpt-4o prompt as the declared primary and any alternative judge
prompts named before the run. Reader answers are already stored (`hypothesis`),
so re-grading needs no new code.

The next `RECEIPT.md` must also state that the single-question-template rules
added after the published run (commits `9c1625e8`, `f253a5b3`, `c0bbfb2a` and
`b805b06b`) were audited and removed: the chronological event-list rescue
(`caf37925`), the referenced-exchange quantity guard (`47c7d76e`), the
achievement and `-ical` summary rescues (`ed6cbcb5`) and the artist-to-album
expansion (`37b89100`), with the wh-subject attestation narrowed to a verbatim
repeat (`26bbcf35`). It must also state that both quality-gate partitions are
LongMemEval development data, so neither is a blind test. The 2026-11-13
receipt keeps its published numbers; a dated note in it records the removal.

## Product-path and scale tracks (offline, development split)

These measure the code agents actually call. All run with `--dry-run` and
`--mode default` or `passages`, so they call no model.

- `--context tools`: each turn is stored through the `capture` write path
  (`MemoryTools._capture_evidence`, memory formation included) with its actor,
  an opaque session id and its haystack date, then read with
  `MemoryTools.search` at each `--budget`. Budgets above the policy default of
  4096 run on a non-default `OperatingPolicy` and are labelled so. Reports
  gold-turn coverage split into turns returned verbatim and turns reachable
  only through a derived hit's provenance, plus `used_tokens`.
  `prepare_context` is not used: it stamps the wall clock as the question time.
- `--context pipeline`: one dated Evidence per round, the ingest consolidation
  job after each (deterministic extractor), then `engine.retrieve` plus active
  observations packed by `compile_retrieved_context` at each `--budget`.
  Reports coverage before and after packing, store composition and
  ingest/retrieve milliseconds. It also runs scored, with the compiled text as
  the reader's history.
- `--context oracle`: the reader gets only the labelled answer sessions, a
  control for how much of the score is the reader.
- `--distractors N` (with `--split dev` and `--context rounds` or `pipeline`):
  pads each store with N seeded, earlier, non-answer sessions from other
  development haystacks, as LongMemEval-M does. It mixes personas: read it as
  retrieval under noise.

```sh
uv run --locked python -m eval.longmemeval_s.run_bench_LongMemEval \
  --data _scratch/longmemeval/longmemeval_s_cleaned.json --split dev --dry-run \
  --mode passages --context pipeline --budget 2000,4000,8000 --run cov-pipeline
```

## Retrieval without model calls

```sh
uv run --locked python -m eval.longmemeval_recall \
  --data _scratch/longmemeval --split dev --modes default,passages,compiler \
  --out work/longmemeval-recall.json
```

This measures source retrieval, not generated-answer accuracy. Abstention rows
remain in the frozen split but are excluded from retrieval-only scoring and
listed in the report. Conversation dates and the question clock use UTC.

Add `--pooled` (development split only) for a growing-store diagnostic: the
development questions' sessions are replayed in date order into one persistent
SQLite store and each question is asked as soon as every session dated at or
before it is stored. The report gives Recall@5/@10 and latency by store size
and the paired difference against the fresh-store score. It is report-only:
pooling mixes personas, so it is never compared with published figures or used
as a regression gate.

## Multi-Granularity Compiler Context (`--mode compiler --context compiled`)

To evaluate Mnemosyne's multi-granularity hybrid retrieval + deterministic temporal-epistemic
memory compiler (`MemoryContextCompiler` in `src/mnemosyne/compiler_context.py`) using the
official unmodified LongMemEval Chain-of-Note reader and GPT-4o judge prompts:

```sh
uv run --locked python -m eval.longmemeval_s.run_bench_LongMemEval \
  --data _scratch/longmemeval/longmemeval_s_cleaned.json \
  --out-dir work/longmemeval-openrouter \
  --reader anthropic/claude-haiku-5.5 \
  --judge openai/gpt-4o-2024-08-06 \
  --reasoning-effort xhigh \
  --reader-tokens 32000 \
  --mode compiler --context compiled --embed cloud --top-k 10 \
  --split dev --workers 2 --run compiler-dev
```

The answer runner also supports `--dry-run` for `default` and `passages` modes.
It builds prompts without calling a model. `dense` plus `--dry-run` is rejected
because generating missing vectors requires a model call. Codex mode supports
`default` and `passages`; it does not silently invoke a separate embedding
provider. The existing OpenRouter path remains available through
`--inference-provider openrouter` with its separately configured key and budget.

## Receipts and limitations

Codex runs write a manifest binding source and dependency hashes, Python runtime,
dataset hashes, selected question IDs and configuration. Resume requires an
identical manifest. A different split, limit, model or code revision needs a new
run name. Completed predictions go to `.jsonl`, failures to `.failures.jsonl`,
and only a complete, failure-free run receives a `.summary.json`. Failed runs
retain their evidence and cannot silently retry into a favorable aggregate.

Accuracy reports use a Wilson 95% interval, including for all-correct or
all-incorrect samples. Small development samples establish functionality, not
superiority. The reader prompts are the official `run_generation.py` prompts,
unchanged and with no benchmark-specific rules or examples; the judge prompts
are the official `evaluate_qa.py` prompts. On the OpenRouter path the default
judge is the official `openai/gpt-4o-2024-08-06` (`--judge` overrides it). Every
`.summary.json` (and the `--dry-run` report) records `git_commit`, `git_dirty`,
`reader_prompt_sha256`, `judge_prompt_sha256`, the `reader` and `judge` model
ids and the `split`. This runner uses the official grading prompt with the chosen judge;
different readers, judges, ingestion methods or context budgets do not establish
a controlled comparison with Hindsight's published score. Production `reflect`
also has a stricter citation protocol than this free-text benchmark reader; this
evaluation does not measure that feature.
