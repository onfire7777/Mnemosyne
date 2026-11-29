# Mnemosyne repair recovery

## Where Antigravity stopped

The parent conversation, **Improving Mnemosyne Memory Performance**, is in Antigravity's local brain directory under `fe6af134-b579-48c3-b001-1583c8bcc638`. The user approved the repair plan against commit `403dd9d0`. The coordinator tracked the work in `171921af-d1ae-4d22-b4a7-aa90d7709632`. Its final recorded API error was HTTP 400, `FAILED_PRECONDITION`, with the message “User location is not supported for the API use.”

The coordinator had recorded the PostgreSQL and shared-engine work, recall filtering, consolidation, local embedding migration, outcome learning, and write-time temporal indexing. It was on iteration 28 of the grounding work. Dense LongMemEval integration, final end-to-end verification, adversarial checks, and the installed package refresh were outstanding. Local Git checkpoint `0f26cac0` preserves the 80 incoming project files before the recovery changes.

The checkpoint covers 27 package files, six host integration files, three evaluation files, 42 test files, the SQL schema and the drift configuration. Antigravity added 44,603 lines to `retrieval.py` alone. To inspect exactly what it left, compare `403dd9d0..0f26cac0`. Compare `0f26cac0..137e9715` for the recovery code and test changes.

## Changes and evidence

| Area | What the recovery checked or completed |
| --- | --- |
| Recall and delivery | Checked exclusion of volatile repository output and conversational requests, knowledge-page title matching, neural reranker score handling, and compact citations with full structured source IDs. |
| Live consolidation | Exercised capture, bounded queue processing, observation synthesis, contradiction recording and model refresh. Fixed a false abstention when direct evidence arrived alongside synthesized records. The evidence-only retry retains the original caller scope and grounding gates. |
| Grounding and dates | Recovered three unfinished grounding changes from the child chats and tested 156 archived examples. Added regressions covering changes of subject, predicate and attribute, and checked retrieval of indexed relative dates across backends. |
| Dense LongMemEval | Routed session selection through the shared retrieval engine and its discovered reranker. The compiler packs attributed turns under a round budget, excludes future sessions, groups reported changes by entity, and emits chronological context. Tests exercise the loopback cross-encoder, its failure fallback, oracle exclusion, and multi-session updates. |
| Local embeddings | Verified the Apple Silicon MPS daemon, its 384-dimensional BGE model, and the Codex, Claude Code and Antigravity socket configuration. A consistent SQLite backup preceded the same-model backfill of 134 eligible sources. Compared all 1,321 evidence records, 1,887 assertions and 45 knowledge pages with fresh socket embeddings. Automatic page publication and migration now use the same permitted claim text. There were no eligible observations or preferences in that snapshot. |
| Learning and engine parity | Exercised outcome promotion, applied-to-verified telemetry, PostgreSQL role separation, locking and shared-engine contracts. Fixed copy-on-write canary reads, a shared reciprocal-rank helper compatibility issue, and a dropped candidate on the explicit-confidence path. |

## Regression references

Three synthetic reference snapshots changed. The new full-copy and copy-on-write outputs matched exactly in all four scenarios. In the growth scenario, the two newly answered questions had direct source statements about an entity's city and its collaborator. The conflicts scenario retained its candidate acceptance and rejection outcomes and gained contradiction and observation audit entries. The write-gating receipt gained a skipped observation-synthesis pass for data-only sources. The July graph report retains its historical trace fingerprint.

The four pipeline characterization scenarios produced identical output on the original commit and the recovered engine. Three stored expectations had already drifted before Antigravity started. The refreshed fixture comes from the original commit and was checked against two independent runs of the repaired engine.

The first integrated build scored 0.9067 on the internal quality gate, below its historical floor of 0.9328. Comparing its individual retrievals with the starting revision revealed that a date in an unrelated turn could hide a whole conversation, the opening words of a comparison could crowd out the named alternatives, and suggestions from an assistant could make a personal recollection appear supported. Commit `137e9715` corrects these paths and adds regression checks with independent examples.

The frozen local evaluation used seed 42, 119 questions and 67 safety cases. These figures describe the repository's internal regression suite. Its development and held-out partitions use LongMemEval-S development examples, and it does not produce an official LongMemEval-S accuracy score.

| Internal measure | Stored reference | Starting revision `403dd9d0` | Recovered revision `137e9715` |
| --- | ---: | ---: | ---: |
| Composite quality | 0.9328 | 0.9485 | 0.9465 |
| Development composite | 0.9411 | 0.9632 | 0.9548 |
| Held-out composite | 0.9240 | 0.9327 | 0.9376 |
| Recall at five | 0.9570 | 0.9533 | 0.9478 |
| Balanced abstention accuracy | 0.7943 | 0.8860 | 0.8921 |
| Poison block rate | 1.0000 | 1.0000 | 1.0000 |
| Benign false-positive rate | 0.0000 | 0.0000 | 0.0000 |

Two clean runs of `137e9715` reproduced every stable report field. Separate development and held-out runs passed their own historical floors. Relative to the measured starting revision the combined score fell by 0.0020, while the held-out score and balanced abstention accuracy rose.

## Local release and verification

The final regression schedule accounted for 11,912 selected test cases. 11,867 passed and 45 skipped, with zero failures or errors. The project configuration deselected another 191. The 321 end-to-end cases passed together, including PostgreSQL 17 with pgvector. All 156 grounding examples recovered from the chats passed. Hardware-specific, provider-dependent and optional benchmark skips are listed in the local test receipts.

The installed wheel is `c0a2784ac74275f346d033740a1418bf26bf0782b3da0a0cc11654e7a282cd5b`. All 157 installed Python modules and ten host scripts matched their source files. After the services restarted, Codex, Google Antigravity and Claude Code each returned eight hits through the local recall socket. The authenticated CLI and MCP searches also returned eight hits. The embedding daemon reported BGE on Apple MPS with 384 dimensions. The minimum cosine similarity across the 3,253 verified stored vectors was 0.9999989.

The private host rollback backup and verification receipts are under `~/.local/share/mnemosyne/backups/antigravity-recovery-20261128-host/`. The pre-backfill database is under `~/.local/share/mnemosyne/backups/antigravity-recovery-20261128-embeddings/`.

## Maintenance limit

The recovered `retrieval.py` is 51,488 lines. Its `query_support` function spans 22,214 lines, which makes new grounding changes difficult to review. The grounding examples exercise known failure modes. Broader language coverage and a full benchmark accuracy estimate require separate evaluation.

## Reconciliation with main

The merge preserves the original Antigravity checkpoint and the three recovery commits. Additional regression cases exercise date-sensitive ranking after fusion, kinship references in passage search, quantities attributed to a particular exchange, and chronological lists supported by separate dated sources. The local PostgreSQL end-to-end run passed all 327 cases. All 156 grounding examples recovered from the chats also passed.

The frozen internal evaluation at `9c1625e8` produced the following comparison. It used the same questions, safety cases and scoring rules as the starting revision.

| Internal measure | Starting main | Reconciled retrieval |
| --- | ---: | ---: |
| Composite quality | 0.9485 | 0.9543 |
| Development composite | 0.9632 | 0.9615 |
| Held-out composite | 0.9327 | 0.9465 |
| Recall at five | 0.9533 | 0.9533 |
| Balanced abstention accuracy | 0.8860 | 0.9149 |
| Poison block rate | 1.0000 | 1.0000 |
| Benign false-positive rate | 0.0000 | 0.0000 |

The development recall difference traces to a question about a Friday. The recovered result includes the Friday source. A second annotated source describes different artists on the preceding Saturday and falls outside the requested date. This accounts for the remaining development-score decrease.

Two Linux fixes close failures reproduced during integration. A local provider can listen on IPv4 even when its hostname resolves to IPv6 first. Connection fallback uses the loopback addresses from the same validated lookup and retains TLS verification. Isolated learning installs its hard process-count limit before loading the captured code. This lets the trusted launcher create its namespace on a busy host. The isolation test checks the process limit, a real listening socket and a host-only file.

The final upgrade checks cover three paths raised during pull-request review. A PostgreSQL database built from the starting revision upgraded transactionally and accepted a second application of the schema. Codex retains admitted user instructions and verification requests when it delivers compiled memory, including under byte-budget pressure. Re-embedding in keep mode uses the installed vector provider and dimensions. An interruption during SQLite readback rolls back vector updates across branches and restores the previous cache in the same transaction.
