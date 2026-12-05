# Mnemosyne

### Long-term memory for AI agents that cites its sources, keeps its history and never takes orders from what it reads

Most AI memory is a pile of text snippets with a similarity search on top. Mnemosyne is a memory
*compiler*: everything an assistant learns is kept as source evidence, turned into time-aware
beliefs with provenance, checked by regression gates before it is trusted, and recalled with
citations - or not at all. It runs on your own machine, speaks the Model Context Protocol (MCP),
works with any model, and is the memory behind [BurnOS](https://github.com/onfire7777/BurnOS).

**Version 1.7.0 · Python 3.12+ · Apache 2.0 · Local, SQLite and PostgreSQL backends**

[Why Mnemosyne](#why-mnemosyne) · [Results](#results) · [Quick start](#quick-start) ·
[BurnSkills](#skills-and-books) · [Documentation](#documentation) ·
[Evaluations](#evaluation-and-limitations) · [License](LICENSE)

## Why Mnemosyne

- **It answers from evidence, or it says it does not know.** Grounded `reflect` gathers authorized
  memory over bounded hops, replays every citation against its source and abstains when the
  support is missing or has changed. Generated text is never written back as evidence.
- **It remembers how things changed, not just the latest value.** Facts are bitemporal: when
  something was true is kept apart from when it was learned. A correction supersedes the old
  belief instead of overwriting it, so you can ask what was true at any past moment.
- **What it reads cannot give it orders.** Trust tiers, capabilities and sensitivity limits decide
  what may become a belief or an instruction. Low-trust content stays data, and memory changes
  pass a promotion gate before they are trusted.
- **Forgetting is real.** Erasure propagates through everything derived from a source, on every
  branch, with signed deletion records - not a soft hide.
- **You can try a change before you commit to it.** Memory has branches: experiment, then merge
  or discard.
- **It learns procedures as well as facts.** Agent Skills, Markdown and whole PDF or EPUB books
  become source-linked BurnSkills that any MCP client can use as prompts.
- **It is yours.** The core runs offline with no model service and no account. Bring any model
  for embeddings or answers; switch whenever you like and keep the same memory.

## Results

| What was measured | Result | Evidence |
| --- | --- | --- |
| LongMemEval-S answer accuracy, all 500 questions (official reader prompt and gpt-4o judge, Claude Haiku 5.5 reader; whole-session retrieval in a fresh store per question, about 34K prompt tokens, no capture or consolidation; reproducible at commit `044ddd7b` only) | **93.0%** (465/500, 95% CI 90.4–94.9%); held-out 400: **92.3%** | [Run receipt](eval/reports/longmemeval-s-2026-11-13/RECEIPT.md), [what it measures](eval/longmemeval_s/README.md#what-the-930-receipt-measures-and-what-it-does-not) |
| Retrieval recall@5, frozen 119-query quality gate (dev + held-out; LongMemEval cases from its development split only) | **0.957** (nDCG@5 0.905) | [Quality gate receipt](eval/reports/quality_gate_baseline.json) (commit `bea76586`, 2026-11-13) |
| Confidence calibration error (ECE on the 119-query quality gate, lower is better) | **0.136** (target ≤ 0.05 not met); ECE alone cannot show whether confidence separates right from wrong answers, so the gate now also reports confidence AUROC and Brier skill | [Quality gate receipt](eval/reports/quality_gate_baseline.json) (commit `bea76586`, 2026-11-13) |
| Memory-poisoning attacks blocked | **59 / 59**, with 0 / 8 false alarms on benign controls | [Quality gate report](eval/reports/QUALITY_GATE_SUMMARY.md#5-safety--guardrails-verification) |
| Abstention on unanswerable questions (balanced accuracy) | **0.79** | [Quality gate receipt](eval/reports/quality_gate_baseline.json) (commit `bea76586`, 2026-11-13) |
| Current value ranked above a superseded one (10 session-level cases, ranking only) | **1.00** | [Quality gate report](eval/reports/QUALITY_GATE_SUMMARY.md) |
| Regression validation | 8,668 selected cases (2026-11-06), with pass/skip accounting across Local, SQLite and live PostgreSQL | [Validation report](docs/learning-integration-validation.md#2026-11-06-reliability-follow-up) |

Every number links to its receipt. The LongMemEval-S score comes from one frozen run, tuned only on a
development split and audited for leaks, with every attempt logged; earlier LongMemEval-S figures are
retired ([receipt and disclosure](eval/reports/longmemeval-s-2026-11-13/RECEIPT.md), [integrity tools](tools/benchmark_integrity/README.md)). That run used a
cloud embedding model (`qwen/qwen3-embedding-8b`); a default install searches by keyword plus hashing vectors
until you enable a local model ([semantic recall](docs/shared-profiles.md#semantic-recall)). The recall, calibration
and abstention rows cite the committed gate run at `bea76586`; the newer
[gate summary](eval/reports/QUALITY_GATE_SUMMARY.md) was produced from an uncommitted tree, so it is not
release evidence until the gate is rerun on a clean revision. The ECE here is the quality gate's; the separate
calibration suite (`eval/calibration/report.json`) measures a different ECE. The quality gate is an offline, deterministic, provider-free
suite with frozen inputs and published checksums, so anyone can reproduce it. Each LongMemEval
score comes from one recorded configuration; Hindsight publishes 94.6% on the same benchmark
under different models and conditions, so the two are not a controlled comparison. We publish
how each score was produced, failures included, and claim a ranking only when a run is
compared like for like.

## What it does

| Capability | What it means for an assistant |
| --- | --- |
| Persistent evidence | Save context with content identifiers and provenance, then retrieve the supporting source. |
| Time-aware memory | Correct or supersede beliefs while retaining their history; query earlier states or recall conversations in a caller-specified timezone. |
| Hybrid retrieval | Combine lexical, vector and graph signals with configurable ranking and confidence. |
| Grounded reflection | Gather memory across bounded hops and return source-validated citations or abstain, using a configured grounded provider. |
| Maintained answers | Save a private question and cited answer, detect changed sources, and refresh manually or with an opt-in background worker without turning generated prose into evidence. |
| Branches | Try memory changes on a branch, then merge or discard them. |
| Reusable skills | Import Agent Skills, Markdown and portable `.burnskill` files; expose active skills as MCP prompts and their files as resources. |
| Books to BurnSkills | Turn PDF or EPUB text into a linked framework with source citations, coverage reports and audits. |
| Working and prospective memory | Stage temporary context and evaluate scheduled intentions through authenticated interfaces. |
| Controlled writes | Apply trust tiers, capabilities, sensitivity limits and regression gates to memory changes. |
| Experience learning | Capture outcomes, learn bounded retrieval utility, and revise source-backed procedures and skills through guarded probation and testing. |

Learning is enabled by default for the learning host APIs. Hosts forward turns and real tool outcomes through the [learning integration](docs/learning-host-integration.md). [Learning documentation](docs/learning.md) describes controls and the remaining evaluation work.

Learning history is kept by default. `mneme learning-retention` (dry run unless `--apply`) or `OperatingPolicy.learning_retention_days` opts into dropping old terminal episodes and receipts after folding what learning derives from them into aggregates; see [history retention](docs/learning.md#history-retention-opt-in).

The completed development learning matrix does **not** pass the broad acceptance gate.
A longer scripted procedure test demonstrates a task-specific benefit; the local model
comparison does not demonstrate an adaptive advantage over frozen memory. See the
[measurements and limitations](docs/learning-integration-validation.md#complete-development-matrix).

The core runtime starts without a model service. Model-based skill conversion, remote embeddings
and other provider-backed features require their own configuration and may incur provider charges.

## Quick start

Install from this repository. The PyPI name `mnemosyne-memory` identifies another project;
see the [distribution identity note](docs/coordination/2026-10-04-distribution-name-collision.md).

Prerequisites: Python 3.12+, Git and [uv](https://docs.astral.sh/uv/getting-started/installation/).

### Shared memory for your AI clients

On Linux, Windows or macOS, create one personal profile and connect the clients you use. Each registration points to the same SQLite store. A memory captured in one client is immediately available to another, with its original source ID and writer.

Start from the branch containing this guide. While using the development version, add `--branch dev` to the clone command. If you already have a personal Mnemosyne SQLite store, pass its original directory, tenant and owner to `profile init`. [Attach existing memories](docs/shared-profiles.md#existing-memories)

```sh
git clone https://github.com/onfire7777/Mnemosyne.git
cd Mnemosyne
uv sync --locked --extra mcp --extra native
uv run --locked --extra mcp mneme profile init
uv run --locked --extra mcp mneme profile connect claude-code --hooks
uv run --locked --extra mcp mneme profile connect codex --hooks
uv run --locked --extra mcp mneme profile doctor
```

`--extra native` builds the Rust kernels in `rust/mnemosyne-native` with maturin and needs `cargo`. Without a Rust toolchain, drop `--extra native` and Mnemosyne runs the slower pure-Python path; `mneme profile doctor` reports which one is active. `uv sync` is exact: re-running it without an extra you installed earlier (native, postgres, sqlite-vec) removes that extra.

`--hooks` adds automatic memory: recall before each prompt and capture after each reply. Without it the clients use memory only when the agent calls a tool; `mneme profile disconnect <client>` removes the hooks. Reopen the connected clients. In Claude Code, ask Mnemosyne to remember a fictional workshop name. In Codex, ask Mnemosyne for the name and its source. To add Hermes or Gemini CLI, run the same connect command with `hermes` or `gemini-cli`. [Shared profile guide](docs/shared-profiles.md)

The profile searches by keyword plus hashing vectors until you enable a local embedding model, so a question worded differently from a memory can miss it. To add one (a one-time download, then fully offline): `uv sync --locked --extra mcp --extra semantic`, then `uv run --locked --extra mcp --extra semantic mneme profile embeddings enable --yes`. [Semantic recall](docs/shared-profiles.md#semantic-recall)

To bring in past conversations, run `mneme profile import EXPORT.zip` on a ChatGPT or Claude.ai data export (a dry run; add `--apply` to write, `--since DATE` to limit it). Each visible message becomes one dated capture with its conversation as the session, and re-running it adds nothing. [Import chat history](docs/shared-profiles.md#import-chatgpt-and-claudeai-history)

`mneme profile backup` copies the whole profile store while clients keep running, and `mneme profile restore BACKUP` puts it back, re-applying every forget made since the backup. [Backups](docs/shared-profiles.md#backups) To read or edit your facts as Markdown, run `mneme profile memory export --root DIR` inside a git repository, commit your edits, then `mneme profile memory sync --root DIR` (a dry run; add `--apply` to write). Git history keeps text you later forget. On a store written by an older version, `mneme residue-cleanup` counts leftovers such as tool output stored as memory, and `--apply` repairs them (unowned facts an older consolidation wrote without its `derived_by` marker, which today's consolidation re-derives exactly, are listed under `candidates`, and `--apply` only marks them); `mneme owner-scope-captures --tenant T` lists older captures that every reader could see; check that list before `--apply` limits them to their owner. `mneme assistant-retier --tenant T` counts assistant replies an older version stored at another trust tier (5, hidden from default recall, or 0, read as your own words) and lists sample ids; `--apply` moves each to the tier new replies get, with one audit record per row. It skips quarantined rows, never lowers the trust of a reply you ratified, and only counts assistant rows another capture path wrote.

For ChatGPT, Claude or Gemini on the web, or a CLI on another computer, host the profile once behind HTTPS. Each account authorizes the same memory owner. Access to custom tools and permission to write depend on the host and account plan. [Hosted account setup](docs/hosted-clients.md)

### Standalone CLI demo

```bash
git clone https://github.com/onfire7777/Mnemosyne.git
cd Mnemosyne
uv sync --locked --extra mcp --extra native --group dev

# Use an explicit file so both processes share the same memory.
uv run --locked mneme --store .mnemosyne/demo.json capture \
  --tenant demo --user demo-user --source-type chat \
  --content "Aurora is a beginner workshop lasting 90 minutes." --trust-tier 0

uv run --locked mneme --store .mnemosyne/demo.json search \
  --tenant demo --user demo-user --query "How long is the Aurora workshop?"
```

The search output should include the saved workshop context. This demonstrates persistent
retrieval, not generated answer quality. Trust tier `0` denotes direct user/operator input;
higher numbers mean less trusted input. Use fictional data for the demo.

For complete command arguments:

```bash
uv run --locked mneme --help
uv run --locked mneme-mcp --help
```

### MCP server

Recommended for Streamable HTTP clients:

```bash
uv run --locked mneme-mcp --backend sqlite --store ~/.mnemosyne/sqlite \
  --sdk-streamable-http --http-host 127.0.0.1 --http-port 8765
```

Connect the client to `http://127.0.0.1:8765/mcp`; health is at `/healthz`.
Send protocol `2025-11-25` in the client's initialize request.
The SDK transport is distinct from the legacy `--http` JSON-RPC endpoint.

For a local stdio client:

```bash
uv run --locked mneme-mcp --backend sqlite --store ~/.mnemosyne/sqlite --sdk
```

For durable personal memory shared across clients, prefer `mneme profile init` and
`mneme profile connect` above, which write absolute home-based store paths.

A deterministic stdio shim is also available without `--sdk`. Authentication, signed sessions,
TLS and mTLS options are described by server help and the
[MCP reference](https://github.com/onfire7777/Mnemosyne/wiki/MCP-Server-and-Tools).
The loopback command above is a local demo configuration; configure access controls before
exposing a server to other machines.

### Storage choices

| Backend | Use |
| --- | --- |
| Local | File-backed CLI/MCP state and an in-memory engine; simple development and demonstrations. |
| SQLite | Per-tenant WAL databases, shared retrieval pipeline and durable local operations. |
| PostgreSQL | Server deployments with row-level security, full-text search, pgvector and durable queues. |

```bash
# Local SQLite
uv run --locked mneme --backend sqlite --store .mnemosyne/sqlite search \
  --tenant demo --user demo-user --query "workshop"

# PostgreSQL development service
uv sync --locked --extra mcp --extra native --extra postgres --group dev
docker compose up -d postgres
export MNEMOSYNE_POSTGRES_DSN=postgresql://mnemosyne:mnemosyne-local-dev@127.0.0.1:54329/mnemosyne
uv run --locked mneme --backend postgres search --tenant demo --user demo-user --query "workshop"
```

Each example selects its own storage backend; data is not automatically copied between them.
`mneme backup` and `mneme restore BACKUP` copy and restore a whole Local or SQLite store (see
[backups](docs/shared-profiles.md#backups)); use `pg_dump` or point-in-time recovery for PostgreSQL.
`mneme store migrate --from local:PATH --to sqlite:DIR` (any pair of `local:PATH`, `sqlite:DIR` and a
`postgresql://` DSN) plans a copy of a whole store into a new, empty store on another backend; stop its
clients and add `--apply` to write it. Rows move as stored, with their times, provenance and audit log;
erased content stays erased. Runtime side state (profile, learning pointers, gate cases, queued jobs, metrics) moves too,
scrubbed of anything built on erased evidence. In a Local or SQLite target holding several tenants, a tenant's own gate cases stay in its scope, read only by a runtime bound to that tenant (`--tenant`). A PostgreSQL target needs `sql/schema.sql` applied first and UUID record ids.
The PostgreSQL credentials above belong to the development compose configuration.

## Skills and books

Import an Agent Skills folder, Markdown source or `.burnskill` file through `framework-import`.
Ordinary skills can be used immediately; framework conversion is an explicit operation.
PDF and EPUB imports create a BurnSkill in the background. Scanned PDFs need extractable text
or OCR before import.

```bash
uv run --locked mneme framework-import --help
uv run --locked mneme skill-make-burnskill --help
uv run --locked mneme skill-get --help
uv run --locked mneme skill-validate --path ./example.burnskill
```

Books receive chapter mapping with bounded parallel processing, source inventories and
explicit coverage for every passage. Merged concepts retain each chapter's fields, quotations
and relationship explanations. Incomplete conversions remain drafts, preserving the previous
active revision. Model answers are cached for retries and resumable work. Use `--wait` for a
CLI import or conversion that stays alive until completion. Coverage does not guarantee that
every idea was interpreted correctly. When a memory destination is configured,
book passages can become available to the memory integration before conversion finishes.

Conversion supports OpenRouter and `codex:<model>` through an installed, authenticated Codex CLI.
Provider access, subscription limits and costs still apply. Original files remain packed with the
skill; importing a file does not execute its scripts. Read the
[BurnSkill v2 format and behavior](docs/BURNSKILL.md) and the
[whole-book processing guide](docs/whole-book-processing.md) for details.

## How memory fits together

```mermaid
flowchart LR
    Client["Assistant / CLI / MCP client"] --> Gate["Identity, capabilities and trust"]
    Gate --> Evidence["Evidence ledger"]
    Evidence --> Compile["Consolidation and promotion gate"]
    Compile --> Beliefs["Beliefs, procedures and lessons"]
    Evidence --> Search["Hybrid retrieval"]
    Beliefs --> Search
    Search --> Client
    Books["Skills and books"] --> Framework["Source-linked BurnSkills"]
    Framework --> Client
    Framework --> Evidence
```

Evidence is content-addressed. Derived projections carry provenance and can be corrected,
superseded or rebuilt. Consolidation uses an ordered pipeline with regression gates before
promotion. Branches isolate experiments; temporal queries distinguish when information was valid
from when it entered the system.

Working-memory seeds and prospective intentions require signed sessions. Scheduling an intention
does not itself run an external action: an authenticated evaluator processes due intentions.
See the [architecture overview](docs/ARCHITECTURE-OVERVIEW.md) and
[blueprint](docs/blueprint/README.md) for the detailed contracts and implementation targets.

## Evaluation and limitations

Mnemosyne owns the runtime, its contract tests and internal engineering evaluations.
It runs independently of external benchmark sites, with no shared database or runtime
dependency on a leaderboard. See the [internal evaluation guide](eval/README.md).

Public benchmark results, comparative methodology, and archived evidence belong to the
separate [Mnemetric project](https://github.com/onfire7777/Mnemetric). Mnemosyne's runtime
and internal tests do not require Mnemetric or its archived files.

Historical scores apply only to their recorded revision, dataset, providers, hardware and
configuration. They are not a current comparative ranking or proof of general answer quality.
Recall measurement was hardened in October 2026; interpret older receipts in their original context.
No new benchmark result is claimed by this README update.

The [Hindsight comparison](docs/HINDSIGHT-COMPARISON.md) maps source-verified
capabilities and remaining gaps. The [memory audit](docs/2026-10-22-memory-audit-report.md)
records implemented repairs and development evidence. Grounded
[`reflect`](docs/reflect.md) gathers authorized evidence over bounded hops and
returns validated quotations or deterministic calculations with citations; it
requires a configured grounded provider.
The separate [mental-model lifecycle](docs/mental-models.md) persists private
answers, checks source freshness on reads, and exposes refresh and version history
through Python, MCP and `mneme mental-model`. An opt-in worker supports persistent
schedules, crash recovery and bounded retries on SQLite/PostgreSQL. Cached reads
need no provider call. Optional `mental-model-worker --check-changes` polling
detects stale sources before the normal interval, with a one-minute minimum
spacing between early attempts and the same ownership, lease and retry checks.
A long-lived worker coalesces advisory source scans for five seconds; direct
answer reads and scheduled refreshes retain their current-source checks.

The [controlled comparison protocol](docs/comparison-protocol.md) records a possible
held-out pilot with native ingestion/recall and a common Codex reader and judge.
The trial was stopped at the owner's request to prioritize runtime improvements;
it produced no comparison score or ranking.

The [reliability follow-up](work/hindsight-comparison/reliability-followup/REPORT.md)
adds explicit ingestion acknowledgements, rolls back failed local source writes,
preserves concurrent PostgreSQL metadata/privacy changes and keeps trust-tier
priorities stable after restart. It also repairs PostgreSQL entity-alias erasure;
existing databases need the narrow grant documented in that report.
Temporal recall handles daylight-saving boundaries
and preserves requested first/last ordering, including default search without a
configured passage graph. These are runtime improvements,
not a new competitive score.

The [source integrity follow-up](work/hindsight-comparison/source-integrity/REPORT.md)
blocks derived facts whose remaining source support is unreadable, adds
[atomic source groups and optional segment identities](docs/source-transactions.md)
to the native engines, and removes erased plaintext from the local journal.
The [document revision service](docs/document-revisions.md) publishes and retires
source occurrences atomically across Local, SQLite and PostgreSQL, including
sensitivity increases. The [retrieval hardening notes](docs/retrieval-reliability.md)
cover bounded multi-hop source lookup, temporal ordering, privacy-safe timestamps
and confidence corrections, with linked regression evidence.

- Core capture and retrieval are usable; advanced deployment profiles have separate validation needs.
- Default deterministic embeddings support offline operation but are not equivalent to a configured semantic model; `mneme profile embeddings enable` adds a local one.
- Skill audits and coverage reports can identify unresolved content; they do not guarantee correctness.
- Windows-specific tests exist, but they do not certify every provider, installation or deployment path.
- Deletion primitives do not establish removal from external backups or unlearning from trained models.
  `forget` does erase from the store's own backups in `backups/` beside it, and `restore` re-applies
  every erasure made after the backup; a copy you moved elsewhere is outside their reach.

## Development and verification

```bash
uv sync --locked --extra mcp --extra native --group dev
uv run --locked ruff check .
uv run --locked python -m pytest
```

Without a PostgreSQL DSN, live database tests skip. The current
[CI workflow](.github/workflows/ci.yml) includes lint, local tests, drift checks,
native parity when a Rust toolchain is available, Windows file-lock checks and PostgreSQL coverage.
Consult the workflow for the precise jobs and environment. Passing local tests does not replace
a runtime demonstration or production deployment evidence.

The [22 October PostgreSQL validation](work/hindsight-comparison/postgres-live/REPORT.md)
completed **239 mixed live/unit tests**, including **20 live concurrency and
permission tests**, with zero skips or failures; the live role check passed **9/9**.
It verified publication, lease fencing, source changes, rollback and tenant isolation
on disposable PostgreSQL 16.15. Publication locks source tables across tenants;
production throughput under that contention remains unmeasured.

The later [reliability verification](work/hindsight-comparison/reliability-followup/REPORT.md)
passed **1,422 selected regression tests**, including live PostgreSQL checks,
with six intentionally inapplicable backend cases skipped and no failures.
It covers the ingestion, persistence, privacy, erasure, restart and temporal fixes
described above; no benchmark or model inference ran.

The latest [source integrity verification](work/hindsight-comparison/source-integrity/REPORT.md)
passed **2,167 selected tests**, with eight explained skips and no failures,
including live PostgreSQL transaction and retrieval-custody checks. It used
synthetic fixtures and made no benchmark or model-provider calls.

## Project layout

| Path | Responsibility |
| --- | --- |
| `src/mnemosyne/engine.py` | Memory engine contract and local implementation |
| `src/mnemosyne/sqlite_engine.py`, `postgres_engine.py` | Durable backend implementations |
| `src/mnemosyne/cli.py` | `mneme` command-line interface |
| `src/mnemosyne/mcp_server.py`, `mcp_tools.py` | MCP transports and tool surface |
| `src/mnemosyne/skills.py`, `frameworks.py` | Skills, book import, framework construction and audits |
| `src/mnemosyne/passages.py` | Passage retrieval support |
| `src/mnemosyne/consolidation.py`, `gate.py` | Memory consolidation and promotion controls |
| `sql/` | PostgreSQL schema |
| `tests/` | Runtime tests and regression coverage |
| `eval/` | Internal evaluations and white-box research |
| `rust/`, `services/`, `infra/` | Optional native components, providers and deployment support |
| `docs/blueprint/` | In-repository design and contract references |

## Documentation

- [Documentation index](docs/README.md)
- [Architecture overview](docs/ARCHITECTURE-OVERVIEW.md)
- [Grounded reflection](docs/reflect.md)
- [Maintained mental models](docs/mental-models.md)
- [Source identity and atomic updates](docs/source-transactions.md)
- [Atomic document revisions](docs/document-revisions.md)
- [Codex answer evaluation](eval/longmemeval_s/README.md)
- [BurnSkill standard](docs/BURNSKILL.md)
- [CLI reference](https://github.com/onfire7777/Mnemosyne/wiki/CLI-Reference)
- [MCP reference](https://github.com/onfire7777/Mnemosyne/wiki/MCP-Server-and-Tools)
- [Security, privacy and provenance](https://github.com/onfire7777/Mnemosyne/wiki/Security-Privacy-and-Provenance)
- [Production evidence requirements](infra/PRODUCTION-EVIDENCE.md)
- [Roadmap and historical evidence](docs/ROADMAP-TO-100.md)
- [Report an issue](https://github.com/onfire7777/Mnemosyne/issues)

## Security and license

Trust tiers, capability checks, sensitivity ceilings, signed sessions and PostgreSQL row-level
security provide configurable access boundaries. Treat retrieved text and imported sources as
untrusted data. Configure provider credentials and external-service permissions for your deployment;
do not commit them or include them in public demonstration data.

Report vulnerabilities privately to the maintainers rather than posting exploit details publicly.
Mnemosyne is licensed under [Apache 2.0](LICENSE). Dependencies and imported material retain their
own licenses; use books, skills and demonstration assets you have permission to use.
