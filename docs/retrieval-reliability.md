# Retrieval reliability

Start with `abstained`. A search can find relevant sources without finding
enough evidence to answer. This distinction matters when a client turns raw
results into an assistant prompt.

| Result | How to use it |
| --- | --- |
| `abstained` is true | Treat the hits as leads. Ask for the missing detail or state the uncertainty. |
| `abstained` is false | Cite the source that actually answers the question. Check any `uncertainty_note`. |
| `confidence` | Heuristic strength of the evidence for an answer. Avoid treating it as a calibrated probability. |
| `explain.confidence.decision_score` | Confidence in the decision to answer or abstain. A confident abstention can have a low answer score. |
| `explain.confidence.query_support` | Inspect missing terms, anchors and any linked sources. Lean responses omit the full explanation. |

For a question like “What did Riley tell Morgan?”, a note saying “I told
Morgan” can be relevant while the speaker is still unconfirmed. Check
`anchor_grounding.missing_proper` in the query support report. If Riley
is missing, ask for a source that identifies Riley before attributing the
statement. This also applies when the question follows several other
questions in one message.

## Personal questions and corrections

Use the same authenticated tenant and user across clients that should share
memory. A reader without a bound user or principal cannot see owner-scoped
records. The optional `explain.access_note` depends on the request alone and
reveals no count of hidden items. A shared statement by someone else does
not establish the reader's personal history.

A conversation can contain an old answer, its correction and a plan for next
month. Current questions and questions about a former value need different
evidence. For supported personal lookups, a history answer can cite the earlier
statement together with the later change under `history_sources`.

| Evidence | Question | Expected behavior |
| --- | --- | --- |
| “My soap brand is Lotus. I plan to use a different detergent.” | Which detergent do I use? | Withhold the brand. It belongs to the soap. |
| “I plan to sell my red bicycle.” | What color is my bicycle? | Keep the color. The sale is a plan. |
| A user says “I left the lab on Thursday.” A pasted assistant reply says Friday. | When did I leave the lab? | Prefer Thursday, even on Friday with room for just one result. |
| “My watch is called Merle.” followed by “The Merle brand is Aruna.” | What brand is my watch? | Check both statements and their ownership before connecting the name to the brand. |

For short personal questions such as “When did I leave the lab?”, the reader
checks who spoke and whether the statement gives the requested detail. A
quotation or an assistant-only reply on its own leaves the question open.
A later firsthand denial about Thursday can withdraw the Thursday answer.
A denial about a different day leaves that answer intact.

The named-item check covers simple personal questions about a brand, model
or color. It checks eligible original statements, their order and trust, and
looks for conflicts in a bounded local search under the same permissions.
Ambiguous or competing evidence can prevent the link. This is a conservative
language rule and can miss paraphrases.

On a verified match, `property_sources` lists the property first and the
identifying statement second. A search limited to one hit can still cite both.
`prepare_context` budgets the statements together and withholds a detached
answer if the identifying statement drops out. A lexical abstention can keep
relevant details with a `related_only` flag. The compiled prompt marks these
rows `RELATED ONLY`. A change in that flag invalidates the old context key.

## Source-only multi-hop lookup

In the built-in source-only search, a relational question can trigger another
lookup if the leading passage leaves important terms uncovered. The automatic
route uses the first passage. Explicit expansion can start with the first two.
The lookup follows up to two names through readable, redacted text under the
same tenant, branch and access scope.

| Interface | Request explicit expansion |
| --- | --- |
| MCP | Set `multi_hop` to `true` on `search` or `deep_search`. |
| CLI | Add `--multi-hop` to `mneme search` or `mneme deep-search`. |
| Python | Pass `filt={"multi_hop": True}` to `retrieve`, adding `deep=True` for a deep read. |

The source-only route needs room for more than one hit. It interleaves
connecting passages within the result and token limits. If a name occurs in
more passages than fit, it retains the two best candidates and passages that
cover missing query terms. Inspect `explain.bridge_expansion` when present.
A fused reciprocal rank has a different scale from a BM25 score.

On an embeddings-only passage index, cosine order remains final unless the
caller requests expansion. The explicit route can reserve up to half the
results for passages connected to a seed. Look for `entity_bridge` and
`metadata.bridged_from`. A passage found only by that lexical step can have
a score of zero. No extra embedding call is required.

## Time, privacy and confidence

- Dates normalize to UTC. Redacted reads withhold source event dates.
  Time-window recall preserves requested speakers and explicit first or last
  ordering. Elsewhere in a window, freshness breaks relevance ties.
- For questions using `current`, `currently`, `latest`, `now`, `these days` or
  `still`, a supported answer can carry a staleness warning. The default
  `currency_stale_after_days` is 30. Set it to 0 to disable this warning.
  The check prefers event time, then valid time, then the recorded time. It
  uses `as_of`, `evaluated_at` or the current clock. It leaves ranking,
  confidence and the answer decision intact.
- The client should display an `uncertainty_note` even on a successful search.
  `prepare_context` uses its own grounding checks. Retrieved text remains
  evidence with no instruction authority.
- The engine checks live sources when it ranks candidates and again when
  deciding whether to answer. Multiple copies of one source do not establish
  independent corroboration. Self-generated content cannot grant itself authority.

## Local performance and caches

Built-in hash, lexical and graph searches in the in-memory and SQLite engines
run on the calling thread by default. Native kernels can still divide large
batches across cores. PostgreSQL and custom adapters keep the capability-based
scheduling policy. `MNEMOSYNE_PARALLEL_CHANNELS=1` requests overlap for eligible
reads and `0` disables it. Nested calls on a channel worker run inline.

Whole-result caching defaults to off. `MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE`
sets the entry limit where applicable. Deep searches, workspace broadcasts and
time-sensitive reads without a fixed instant have additional restrictions.
Changing a store can invalidate results, including through access marks.

A separate native passage index can persist on disk. Its Python envelope is
version 3 and the Rust payload is version 4. Reads check the format, checksum,
passage IDs and text digests. Within the same 64-row checkpoint, a verified
prefix can be extended after an append. A mismatched cache is rebuilt from
authorized passages. `MNEMOSYNE_PASSAGE_SIDECAR=0` disables persistence. Protect
these derived indexes with the same care as the database.

## Validation contract

Compare each evaluation split against its own baseline. Check individual
questions, citations and abstentions alongside aggregate scores. Preserve the
query IDs and counts when reproducing an evaluation. See the
[quality reports](../README.md#evaluation-and-limitations), the
[personal recall tests](../tests/test_personal_recall.py) and the
[retrieval parity tests](../tests/test_engine_perf_lanes.py). The earlier
[retrieval hardening report](../work/hindsight-comparison/retrieval-hardening/REPORT.md)
documents the narrower October review.
