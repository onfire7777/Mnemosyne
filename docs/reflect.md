# Grounded reflection

`reflect` answers questions from authorized long-term memory through the same
bounded, multi-hop orchestrator used by the grounded evaluation path. It is
available as an MCP tool, a Python method, and the `mneme reflect` command.

For example, evidence saying “Ada owns project Zephyr” can lead to another
record saying “Project Zephyr launches Friday.” Reflection can follow that
connection and return “Friday” with the supporting evidence CID, exact span,
and a hash of the cited text. It does not save the generated answer or promote
it into a fact.

## Calling it

With the server's grounded providers configured, an MCP client can call:

```json
{
  "name": "reflect",
  "arguments": {
    "tenant_id": "my-tenant",
    "user_id": "my-user",
    "question": "When does Ada's project launch?",
    "branch": "main"
  }
}
```

Use the server's existing signed-session mechanism in a shared deployment.
With `--require-session`, a valid token binds tenant, user, role, and source
trust before reflection runs. Conflicting tenant/user arguments are rejected;
caller-supplied role and source trust cannot override the token. Without session
authentication, this tool has the same trusted-caller boundary as ordinary
search. Provider commands and models are never MCP arguments.

The equivalent local command uses the configured store and providers:

```sh
mneme --store ./memory.json reflect \
  --tenant my-tenant --user my-user \
  --question "When does Ada's project launch?"
```

Optional scope arguments include `--branch`, `--max-trust-tier`,
`--max-sensitivity`, repeated `--capability-tag`, `--purpose`, and
`--lawful-basis`, plus `--residency`, `--region`, and `--as-of`.
`--as-of` requires a timezone-aware ISO 8601 timestamp. Trust tier zero is the
most trusted; the maximum is a ceiling on the least-trusted tier admitted.
Session-only working memory is not included in this initial reflection surface.
The older `answer` and `eval-answer-batch` commands retain their evaluation-only
requirements.

The result contains `answer`, `abstained`, `claims`, `hops`, and `reader`.
Each claim has `evidence_cids`, exact `spans`, and a `derivation` identifying a
quotation or a deterministic synthesis operation. Span offsets index Unicode
code points in the source string; `slice_sha256` hashes the cited substring's
UTF-8 bytes. Each `reflect` claim also has `evidence_dates` (the recorded ISO day
of each cited record) and, when a cited record has since been replaced by a
newer one the caller can read, `superseded_by` with the newer record's CIDs. The
claim is flagged, not dropped, because a question about the past may need the
older record. Mental-model answers keep their original claim keys. Raw evidence bodies and private read-context fields are not returned
in the trace. Retrieval, reader, or replay failures produce an abstention;
an invalid provider configuration is an explicit configuration error.

When no grounded reader is configured at all (no provider factory and neither
`MNEMOSYNE_GROUNDED_READER_PROVIDER` nor `MNEMOSYNE_QUERY_DECOMPOSER_PROVIDER`
set), reflection runs the same multi-hop assembly with the built-in extractive
decomposer and returns `mode: "evidence_pack"` instead of an answer: `answer` is
empty, `claims` is empty, and `evidence_pack` holds `text` (one dated line per
authorized record, oldest first, with short citation handles; a long record
gets up to three non-overlapping windows around the question's terms, each on
its own line with the same handle), `items`, `citation_map` (handle to full
CID), `truncated`, and `omitted` (records the evidence or character budget left
out of assembly, plus windows the pack's byte budget left out). The pack holds
only windows the caller is already authorized to read, the same scope `search`
returns; the calling model does the reading and counting. `abstained` is true
only when no authorized evidence was found.

## Provider setup

Reflection creates a fresh provider per request using
`CommandGroundedProvider.from_environment()`. This reuses the existing command
or compact-reader configuration and preserves its model, artifact, prompt, and
protocol checks. It does not choose a provider automatically or loosen the
existing identity pins.

For the existing local command path, use a matching trusted installation of the
grounded runtime. The installer below requires a clean, committed checkout and
creates an immutable installation outside the repository; it does not download
the model:

```sh
.venv/bin/python infra/providers/install-grounded-runtime.py
```

Use the printed installation path's `bin` directory for the role commands and
configure the server process before launch:

| Environment variable | Required value for the command path |
| --- | --- |
| `MNEMOSYNE_QUERY_DECOMPOSER_PROVIDER` | `command` |
| `MNEMOSYNE_QUERY_DECOMPOSER_COMMAND` | Absolute path to the installed `bin/role-ladder` |
| `MNEMOSYNE_QUERY_DECOMPOSER_SELECTOR` | `SELECTOR` from `mnemosyne.providers.extractive_decomposer` |
| `MNEMOSYNE_QUERY_DECOMPOSER_CONTENT_SHA256` | `CONTENT_SHA256` from that same matching installed source |
| `MNEMOSYNE_GROUNDED_READER_PROVIDER` | `command` |
| `MNEMOSYNE_GROUNDED_READER_COMMAND` | Absolute path to the installed `bin/role-ladder` |
| `MNEMOSYNE_ROLE_LADDER_LOCAL_COMMAND` | Absolute path to the installed `bin/role-llm` |
| `MNEMOSYNE_GROUNDED_MODEL_SELECTOR` | `MODEL_SELECTOR` from `mnemosyne.providers.grounded_protocol` (currently `qwen3:8b`) |
| `MNEMOSYNE_GROUNDED_MODEL_CONTENT_SHA256` | `MODEL_CONTENT_SHA256` from that matching protocol |
| `OLLAMA_MODEL` | The same pinned model selector |
| `OLLAMA_URL` | The reachable Ollama base URL, for example `http://127.0.0.1:11434` |

The installed Ollama model must match the pinned digest. The
[`local-grounded-candidate.env`](../infra/profiles/local-grounded-candidate.env)
profile documents the existing command runtime and per-command timeout settings;
replace its installation placeholders and verify its source identity values
against the matching install. The compact-reader alternative continues to
require its full endpoint and artifact identity configuration, as validated by
[`grounded_reader.py`](../src/mnemosyne/providers/grounded_reader.py).

Applications embedding `MemoryTools` can inject a trusted
`grounded_provider_factory` instead. Each factory invocation must return a fresh
provider with `decompose(payload)`, `read(payload)`, and `disclosure`, using the
existing grounded protocol. For example:

```python
tools = MemoryTools(engine, grounded_provider_factory=build_my_grounded_provider)
result = tools.reflect(
    tenant_id="my-tenant",
    user_id="my-user",
    question="When does Ada's project launch?",
)
```

The factory is application configuration, not a tool argument. Commands run
without a shell and remain subject to the existing input, output, and timeout
bounds. Configured retrieval and reader providers may make network calls; this
feature does not imply that an external provider is free or local.

## Grounding and current limits

The fixed server-side limits are three hops, four queries per hop, twenty
evidence records, 24,000 evidence characters, and a 2,000-character question.
The first hop retrieves with the question itself plus any named anchors from
it. Later hops follow new named entities found in the admitted evidence, and
fall back to plain words only when no new entity exists. Each hop admits rows in
retrieval-rank order, up to half the evidence budget on the first hop and a
quarter on each later hop; rows past the evidence or character budget are left
out rather than failing the request. Too many queries still fail closed.
Provider commands have per-command timeouts; these limits do not impose one
overall wall-clock deadline for the complete request.

Every retrieval uses the same caller identity and access limits. The standard
path checks the selected passages after the query planner runs. It gathers
the evidence again after the reader answers and compares each hop. A direct
assembly without a reader replays its own hops.

In a multi-step reflection, a note can disappear while a provider is thinking.
Mnemosyne rechecks the sources before using a follow-up query and before
returning the result. The check covers uncited context as well as citations.
An observation or knowledge page can lose access even if its source stays
readable. If a check fails, the controller abstains and clears the compiled
context, step queries and source IDs. A reader that simply cannot answer can
still leave verified context available to the Python caller.

These checks cannot retract text a provider already received. Retrieval does
not reinforce access counts or save generated answers to the memory ledger.
Provider caches and service housekeeping retain their normal behavior.

The reader receives evidence in chronological order. Mnemosyne compares the
full UTC timestamps, using `valid_from` when present and `created_at` otherwise.
This keeps a correction after the earlier statement even when both were
recorded on the same day. Ties preserve the assembled episode order. Undated
records come last.

Each row contains `cid`, `content`, `date` and `superseded`. The date is the UTC
calendar day or null. The supersession flag is true when retrieval identified
a newer record the caller can read that replaced this one. Readers may quote
only the content. Custom readers supplied through `grounded_provider_factory`
receive these same four fields. The compact reader sends only `cid` and `content`
to its inference service.

The built-in command reader returns flat claims of an `operation` and its
`spans`: `quote` selects exact quotations, and the other operations are computed
deterministically over the quoted values: `add`, `subtract`, `multiply`,
`divide`, `compose_date`, `count` (the number of distinct quoted instances),
`date_diff` (days between two quoted `YYYY-MM-DD` dates), and the record-date
operations `recorded_date` (the cited record's day) and `days_between_records`
(days between two cited records' days), which read the records' own dates rather
than quoted text; a saved mental-model answer revalidates them against the
records' current dates.

For arithmetic, quote a complete decimal or a strictly grouped number such as
`1,200` or `1,234,567.50`. A minus sign can precede one currency symbol
(`$`, `€`, `£`, or `¥`). The answer is a plain decimal. Mnemosyne checks the
number against the authorized source even at the edge of a retrieved passage.
The reader still sees only the selected passage. For example, quoting `12` from
`-$12` or `3` from `3.50` cannot turn a refund into a charge or drop cents.
Conflicting currency symbols invalidate the calculation even if the reader
omitted them. Mnemosyne also rejects ambiguous groupings such as `1,00`,
unsupported operations, unknown CIDs, fabricated text and ambiguous synthesis
quotes. When a reader joins two quotations from one passage and the entire gap
is a negation such as `not` or `never`, Mnemosyne drops that claim. Independent
claims with valid evidence can still answer the question.

This reader protocol
(`phase12-candidate-v21`) changes the reader's prompt and serializer digests, so
an installed command runtime must be reinstalled from a matching commit.

This is a grounded reflection surface, not full Hindsight feature parity.
Freeform advisory synthesis, personality-driven reasoning and automatic reflection
writeback are not added by this surface. The separate [mental-model lifecycle](mental-models.md)
can explicitly persist and refresh a private grounded answer; `reflect` remains ephemeral.
Exact-source validation proves citation membership and deterministic computation;
it does not prove that a chosen quotation semantically answers every question.
