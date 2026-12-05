# Retrieval reliability

The October 26 follow-up fixes runtime defects identified while reviewing the
Hindsight parity work. It supplies regression evidence, not a competitive score.

## Source-only multi-hop lookup

Default local retrieval can follow at most two named entities from its first two
readable source passages. Relational questions trigger this when the leading
passage lacks query terms. Callers can ask for it explicitly: `multi_hop: true` on
the MCP `search` and `deep_search` tools, `--multi-hop` on `mneme search` and
`mneme deep-search`, or `filt={"multi_hop": True}` from Python. The explicit form
expands from the top two passages even when the question has no relational cue.
A single-hit budget does not expand. This applies to the existing source-only
fallback, not mixed assertion, external-provider or passage-graph routes.

A bridge list longer than the result size is a hub (an entity named in many
passages). It is trimmed to the rows that hold a still-uncovered question term,
plus at least its two best rows, so one hub cannot flood the top k; lists of k
rows or fewer are kept whole and in order.

On an embeddings-only passage index the cosine order stays final unless
`multi_hop` is set. With it, the same lexical bridge runs from the top two
passages and seats up to half of k bridged passages right after their seed, with
channel `entity_bridge` and `metadata.bridged_from`. It makes no extra embedding
call; a passage found only by the bridge scores 0.0.

Expansion searches the same tenant, branch and authenticated context, using only
redacted source text. The connecting passage and related passages are interleaved
within the existing candidate and token budgets. The explanation includes
`bridge_expansion`; resulting scores are labeled `reciprocal_rank`, not BM25.
Session source labels and process evaluation flags do not disable the route.
This deterministic name lookup is not a general multi-step reasoning engine.

Deep reads (`deep_search`, `retrieve(deep=True)`) on a source-only store take
the same route: scoped BM25 over the readable sources plus this bridge, with the
deep result size. Before, they ranked by hash vectors and the local reranker,
which put the hop-1 memory last. `deep_search` takes `multi_hop` too, so a deep
read can force the bridge on a question that has no relational cue. Deep and
`as_of` reads still name no time window.

## Time, privacy and confidence

- Candidate dates are canonical UTC strings. Invalid event metadata is omitted;
  redacted reads withhold source event dates so metadata cannot repeat hidden text.
- Time-window recall preserves requested speakers and explicit first/last order.
  Otherwise freshness only breaks relevance ties. Future or invalid timestamps
  do not receive an artificial freshness advantage.
- Confidence uses evidence quality, trust, provenance, relative relevance and query
  support. Word overlap no longer forces a 96–100% confidence floor. These remain
  heuristic confidence scores, not a demonstrated probability of correctness.
- `confidence` always means how well the returned evidence supports an answer. An
  abstained packet carries a confidence below the abstention threshold (near zero
  when query support is insufficient); `explain.confidence.decision_score` gives
  the certainty of the answer-or-abstain decision itself.
- Date parsing normalizes supported date/datetime values and rejects unsupported
  types instead of silently treating them as missing timestamps.
- Staleness note. For a question about the present (the whole words `current`,
  `currently`, `latest`, `now`, `these days`, `still`) whose newest returned memory
  is older than the `OperatingPolicy` field `currency_stale_after_days` (default
  30; 0 turns it off), an answer without another uncertainty note gets
  `uncertainty_note: "Newest supporting memory is dated YYYY-MM-DD; verify before
  treating it as current."` A memory is dated by its event time, else its valid
  time, else when it was recorded, measured against the read's `as_of` or
  `evaluated_at` (else now). Hits, ranking, `confidence` and `abstained` do not
  change, and all three engines apply it in their shared `retrieve`.
  BurnOS and other MCP consumers: `uncertainty_note` can now be a string on a
  result that did not abstain. It rides in the field `search`, `deep_search` and
  lean responses already return; `prepare_context` still sets its own
  `uncertainty_note` only for low-grounding support, so injected context is unchanged.
- Owner-scope hint. Captures, ingests and observations are readable only by their
  owner, so a read that names no reader (`user_id`, or a subject/principal in the
  read context) cannot see them. Such a read's `explain.access_note` says so. It is
  set from the request alone, never from what was filtered, so it reveals neither
  whether owner-scoped memories exist nor how many. Lean responses omit `explain`;
  signed MCP sessions always bind `user_id`, so they never carry it.

## Validation contract

The quality-gate tests compare each partition against its matching historical
floor and compare two current executions for reproducibility. Fresh query IDs and
counts are checked. Dataset saturation is a diagnostic; improved scores cannot
fail merely for exceeding the dataset's former ceiling. Invalid thresholds and
inconsistent verdicts fail closed.

No quality-gate benchmark or model inference was run for this follow-up. The
[verification report](../work/hindsight-comparison/retrieval-hardening/REPORT.md)
records targeted native-storage and retrieval tests and their limitations.
