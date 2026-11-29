# Mnemosyne repair recovery

## Where Antigravity stopped

The parent conversation, **Improving Mnemosyne Memory Performance**, is in Antigravity's local brain directory under `fe6af134-b579-48c3-b001-1583c8bcc638`. The user approved the repair plan against commit `403dd9d0`. The coordinator tracked the work in `171921af-d1ae-4d22-b4a7-aa90d7709632`. Its final recorded API error was HTTP 400, `FAILED_PRECONDITION`, with the message “User location is not supported for the API use.”

The coordinator had recorded the PostgreSQL and shared-engine work, recall filtering, consolidation, local embedding migration, outcome learning, and write-time temporal indexing. It was on iteration 28 of the grounding work. Dense LongMemEval integration, final end-to-end verification, adversarial checks, and the installed package refresh were outstanding. Local Git checkpoint `0f26cac0` preserves the 80 incoming project files before the recovery changes.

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

The recovered `retrieval.py` exceeds 50,000 lines. The grounding examples exercise known failure modes. Broader language coverage and a full benchmark accuracy estimate require separate evaluation.
