# MemoryEngine Storage Contract

Normative surface for any Mnemosyne storage engine
(spec `docs/superpowers/specs/2026-07-01-native-acceleration-design.md` §4.0).

## Layer 1 — storage primitives (engine MUST provide)

(a) append-only ledger writes with CID verification
(b) flat scans filtered by tenant/branch/valid-window returning the full §19
    meta-envelope (status, trust_tier, fidelity, confabulation-risk flag)
(c) plain-term lexical candidate retrieval (no operator grammar)
(d) vector top-k (exact, or ANN + exact re-rank)
(e) transactional projection rebuild + per-projection watermarks
(f) embedding_partition split and never-embed rules
(g) branch create/discard and branch-scoped visibility
(h) as-of (bitemporal) reads
(i) cached graph-signal read (graph_ppr(use_cache=True) shape)
(j) durable queue lease surface
(k) prospective-memory intention scheduling, cancellation, listing, and evaluation
(l) working-memory put, get, list, and deterministic expiry

## Layer 2 — app-side compositions (engine MUST NOT reimplement)

retrieval pipeline, PPR computation (`mnemosyne.algorithms.ppr_power_iteration`),
merge semantics (shipped replay-upsert), RRF/MMR/U-curve/budget
(`mnemosyne.algorithms.rrf_fuse`, `mnemosyne.algorithms.mmr_select`,
`mnemosyne.algorithms.u_curve_order`, `mnemosyne.algorithms.fit_budget`),
activation scoring, calibration.
Explicit working-memory promotion is also an app-side composition: the engine
stores working items but does not decide whether to promote them.

## Naming rules

Engine-specific channel names are forbidden in this contract but each engine's
externally REPORTED backend identifiers are pinned verbatim
(`tests/test_backend_name_stability.py`): `postgres-fts`, `postgres-recursive-ppr`,
`local-bm25-lite`, `local-ppr`.

## Conformance

An engine is conformant when `tests/test_shared_engine_contract.py` passes with
its fixture param (`@pytest.fixture(params=["local", "postgres", "sqlite"])`) and the
parity suites (`tests/test_parity_*.py`) pass against the `LocalMemoryEngine`
oracle.

## PostgreSQL upgrade checks

Apply [the schema](../sql/schema.sql) to a new store as the schema owner.
Run clients under a separate role without superuser or row-security bypass
privileges. Before upgrading an existing store, back it up and compare its
policies with the schema. The schema script can replace named policies.

New PostgreSQL stores reserve space on evidence pages for updates
(`fillfactor = 80`). A generated column holds the learning prefix for active
user turns. When a read updates only access metadata and the row still fits
on its page, PostgreSQL can reuse existing index entries. This can reduce
write work on read-heavy stores at the cost of leaving more space per page.

Applying the schema to an existing evidence table keeps its storage settings
and the original metadata expression index. The engine detects which layout
is available. No table rewrite is required to keep using the older layout.

Older engine versions could create `observations` or `knowledge_pages`
with indexes but without their tenant policies. When opening those tables
the engine checks that row security is enabled and forced, and that the
standard policy restricts reads and writes to the current tenant. A schema
owner can repair a missing policy on an unprotected table. A runtime role
may lack the privileges for this repair.

If the engine reports a policy conflict, inspect the table's policies in
`pg_policies` with the database owner. The engine leaves a customized policy
in place and stops the operation. Review any additional policies as well.
Verify cross-tenant reads and writes with the runtime role after the upgrade.

## Evidence ingestion acknowledgement

`append_evidence` returns a CID even when an erased-replay guard or the
self-generation budget prevents storage. A CID alone is not confirmation of
a live source. `IngestionPipeline.ingest` and the MCP/CLI `ingest` response now
include:

- `stored`: the returned CID resolved to live evidence after append.
- `created`: the expected CID was absent before append and live afterward.
- `idempotent`: the expected CID was live both before and after append.

`append_evidence(..., fresh_capture=True)` (keyword-only, default off) skips the
fence a tombstone puts on other cids of the same words; a tombstone at the row's own
cid still blocks it. Only the capture tool and `mneme capture` set it, when the caller
passes `fresh_user_statement` (actor `user`, trust tier 0 or 1, no `mentioned_at`):
if the statement's cid is a tombstone the capture moves it to the first
`<segment>:restated-after-erasure:<n>` document segment whose cid is not one, so the
user's new statement is stored under a new cid that is cited normally, and the old cid
stays erased. Imports (chat exports, capture-batch), backfills, sync, restores and
merges never set it, so their replays of erased words stay blocked.

An erased replay or deferred write has all three flags false. Only `created`
ingestion applies the tier-0 correction shortcut, queues consolidation/media
extraction, or requests background indexing. Ordinary duplicate ingestion
does not repeat these actions.

These flags describe before/after observations, not a transactional queue
receipt or an exactly-once guarantee for concurrent callers. Raw-object
externalization and optional media embedding occur before evidence admission;
`stored: false` does not imply that no object-store or provider work occurred.
The source identity label is not a document revision key. Replacing a document
by forgetting evidence with that label is unsafe because legacy evidence CIDs
can be shared by different source envelopes.

## Prospective-memory contract

`LocalMemoryEngine`, `PostgresEngine`, and `SqliteEngine` provide the same
five-method surface with byte-identical signatures:

- `schedule_intention(self, intention: Intention, *, idempotent: bool = False) -> str`
- `update_intention(self, tenant_id, intention_id, *, user_id, agent_id, session_id, due_at=None, action=None, recurrence_policy=None, expected_revision=None, idempotency_key=None) -> Intention`
- `cancel_intention(self, tenant_id, intention_id, *, cancelled_by, session_id, expected_revision=None, idempotency_key=None) -> None`
- `evaluate_due_intentions(self, tenant_id, *, evaluated_at, trigger_context, operating_point) -> list[Intention]`
- `list_intentions(self, tenant_id) -> list[Intention]`

The engine method is `evaluate_due_intentions`; the MCP tool that wraps it is
named `evaluate_intentions`. The `Intention` dataclass, its trigger constants
(`exact_time`, `time_window`, `event`, `condition`, `dependency_completion`),
`ProspectiveOperatingPoint`, and `TriggerEvaluationContext` are all defined in
`src/mnemosyne/engine.py` and shared by every engine — no dedicated intention
module exists.

**Scheduling.** `schedule_intention` accepts only a canonical `status="scheduled"`
`Intention` whose `evidence_ids` are non-empty, unique, and resolve to live
main-branch evidence for the same tenant and user. The provenance trust ceiling
(`trust_tier <= max_trust_tier`) and the data-only capability check
(`is_write_tainted`) fail closed **before any mutation** — an over-ceiling or
write-tainted origin raises `PermissionError`; missing / erased / cross-tenant /
cross-user evidence raises `ValueError`.

**Creation retries.** CLI `intention-schedule --idempotency-key KEY` and MCP
`schedule_intention(idempotency_key=KEY)` opt into durable creation retries.
The key must be 1–128 printable, non-space ASCII characters. Its identity is
scoped by authenticated tenant, owner, agent and session; token renewal within
the same session preserves that identity. A different session has a different
key scope. The raw key is not stored. Reuse exactly the same request fields;
changed content with the same scoped key raises `ValueError`.

The facade derives a stable intention UUID and calls the engine with
`idempotent=True`. An existing intention must have exactly one matching original
creation digest in the atomically committed audit history. Every retry still
requires current authorization and valid originating evidence. Missing or
ambiguous history fails closed. A removed intention is not recreated from its
retained creation receipt. Local locking / SQLite transactions and PostgreSQL
row locks plus conflict-aware insertion protect concurrent retries.

The response is the original **creation acknowledgement**, including its initial
`scheduled` state, not a current-state query. An update, cancellation, firing or
recurrence advance is never undone by a creation retry. Call `list_intentions`
to observe current state. Erasure/revocation can make retries fail; this is not
a guarantee of replay after deletion of the underlying records. Calls without
a key keep creating distinct intentions. Low-level engine duplicates still
raise unless the caller explicitly requests idempotence.

**Update retries and content revisions.** Request `include_revision=true` on
MCP `list_intentions`, or use CLI `intention-list --include-revision`. Each
returned intention then includes a `revision` token for its complete current
canonical state. This is a content ETag, not a monotonic edit counter: returning
to byte-identical state returns the same token. It does not prove that no
intervening edit occurred. Default list responses remain unchanged.

Pass both `expected_revision` and `idempotency_key` to `update_intention` (CLI:
`--expected-revision TOKEN --idempotency-key KEY`). A new request must match
current state under the engine's lock/transaction. A stale token fails before
mutation. The same key rules apply as for creation, scoped additionally to the
intention and update operation. Reuse the original revision and patch when
retrying; do not replace the revision with a freshly read one under the same
key. A changed patch or revision under that key is a conflict.

The update and receipt commit together, including a receipt for an accepted
no-op. The audit stores key/request digests and the resulting revision, without
another copy of the action payload. An identical retry checks current authority
and provenance, performs no mutation and returns **current state**, including
its `revision`. It may therefore differ from the first response after a later
edit, cancellation or firing. This differs deliberately from the creation
acknowledgement: update returns a state snapshot, not a replayed response body.
Erased intentions cannot be recreated by update retries. Calls without the new
arguments retain their existing behavior and response fields.

**Cancellation retries.** `cancel_intention` / `intention-cancel` accept the
same paired revision/key arguments. Their receipt namespace is separate from
updates and binds the intention, tenant, authenticated cancellation principal
and session. A new request must match current state; a repeated key must retain
its original revision. The cancellation and digest-only receipt commit
atomically. A recognized retry rechecks current provenance and requires the
intention still to be cancelled. A new key targeting already-cancelled current
state records a no-op receipt; retrying that key adds no second receipt.

A concurrent update or firing can win before cancellation. In that case a stale
revision or fired state rejects cancellation; no successful cancellation is
reported. When cancellation wins, evaluation cannot fire that intention. Keyed
CLI/MCP replies include the current `revision`; unkeyed replies remain unchanged.
The public action adapter forwards these fields without refreshing them.

These are opt-in public operation contracts. Their use in a registered M12
workload, live backend validation, recovery and full benchmark admission remain
separate evidence requirements.

**Session-auth contract.** Scheduling does not itself require a session token: the
optional `Intention.session_id`, when present, must be a non-empty string and
binds the intention to that session. `update_intention` and `cancel_intention`
both take a keyword-only `session_id: str` with no default. Only the owning
user/agent may mutate (`cancelled_by` / `user_id`+`agent_id` must match), and only
`scheduled` intentions may be updated. When the stored intention already carries a
`session_id`, a differing token raises
`PermissionError("intention session does not match authenticated session")`; an
empty or non-string token raises `ValueError`. An intention scheduled without a
session binds to the first `session_id` that updates or cancels it. Listing is
tenant-scoped; cancellation is tenant-scoped, restricted to the owning user or
agent, and idempotent.

**Evaluation.** `evaluate_due_intentions` requires an explicit
`ProspectiveOperatingPoint` (a caller-supplied precision/recall point — there is no
engine, CLI, or MCP default) and a tenant-matched `TriggerEvaluationContext`. Due
intentions fire in deterministic `(due_at, intention_id)` order.
`trigger_context.infrastructure_available == False` raises with zero mutation —
unavailable infrastructure never fires. Each fire executes in one atomic
transaction that transitions the intention, appends its provenance-linked audit
record, and writes a durable, content-addressed firing receipt keyed by
`intention_fire_receipt_id(tenant_id, intention_id, occurrence)` (persisted in
`intention_firing_receipts` / `intention_firing_receipts_v2` on Postgres and the
engine-local equivalents on Sqlite), so clock replay (a repeated `evaluated_at`),
retries, and identifier reuse cannot produce a second fire; a backwards clock
raises. Returned intentions are detached values, and retrieval treats their action
and trigger payloads as data only.

**Recurrence & watermark.** An `Intention` carries a `recurrence_policy`
(`{"type": "none"}` or `{"type": "interval", "interval_seconds": …,
"max_occurrences"?: …}`) and a `recurrence_state` (`{"occurrence",
"last_evaluated_at"?, "consumed_signal"?}`). The **recurrence watermark** is
`recurrence_state.consumed_signal` — the latest consumed `event`/`condition` signal
(ordered by `(occurred_at|observed_at, event_id|condition_id)`), which may never be
dated after `last_evaluated_at`. On each fire the engine records the watermark for
the completed occurrence; then, for an `interval` policy that has not reached
`max_occurrences`, it advances `due_at` by `interval_seconds`, increments
`occurrence`, appends a bounded `"reason": "recurrence"` reschedule entry, and
shifts the `exact_time.at` / `time_window.start`+`end` bounds forward. The
watermark-plus-`last_evaluated_at` cursor is what prevents re-consuming a signal or
double-firing an occurrence; an `OverflowError` on the next due date ends the
recurrence rather than poisoning tenant-wide evaluation.

## Working-memory contract

The same three engines provide `put_working`, `get_working`, `list_working`, and
`expire_working`. A `WorkingMemoryItem` is tenant-, session-, and item-scoped,
must cite live evidence for the same tenant, user, and session, and has a TTL in
the interval `(0, 24 hours]`. Reads expose active items over the half-open window
`created_at <= as_of < expires_at`, return detached values, and never expose an
item across a tenant or session boundary. Working content remains outside the
durable evidence ledger and is never promoted implicitly.

Explicit promotion is an app-side `PromotionGate` operation exposed as the MCP
`working_promote` tool and CLI `working-promote` command. It requires
consolidator or operator authority and explicit regression cases. Durable state
is retained on the main branch only when the gate passes; the source working
item is not mutated or deleted by promotion.

Expiry is deterministic and audited. `expire_working` selects only active items
whose `expires_at <= expired_at`, orders them by deadline, session, and item ID,
and atomically records the transition and audit receipt. Its optional
`session_id`, `user_id`, `agent_id`, `task_id`, and `branch` selectors are
conjunctive scope restrictions; omitting them is the supported tenant-wide
sweep. Repeating the same sweep returns no items.

## Read history across branches

A read belongs to the branch where it happened. Suppose you open a draft,
read a fact twice there and read it once on the main branch. Merging the
draft leaves the main branch with one additional read. It also preserves
the last read and transaction time of an unchanged fact, including a
retracted one. The merge receipt records which facts matched. Reordering
the same citations gives a fact no new support.

These rules apply to merges performed by this version. Earlier releases
could refresh timestamps during an unrelated merge. The stored history
cannot reliably distinguish those updates from actual reads.

## Cross-engine assertion-identity map

Every engine's branch `merge(frm, into, tenant_id)` returns a `MergeReport`
(`src/mnemosyne/models.py`) whose trailing `assertion_id_map: dict[str, str]` maps
each promoted **source** assertion id to its **actual durable destination** id —
one complete entry per promoted assertion, including identity mappings. Local and
Sqlite frequently preserve the source id (an identity entry); Postgres mints a
deterministic per-`(source id, target branch)` clone id via
`_merge_clone_assertion_id` (a `uuid5(NAMESPACE_URL, …)`) so replaying the same
merge converges through `ON CONFLICT (id)` instead of duplicating rows. Destination
values need not be unique — several sources may absorb into one existing peer.
A row `branch()` copied from the merge target replays onto the row it was copied
from on every engine (Local shares ids, Sqlite records `branch_copies`, Postgres
derives the copy id as `md5(origin id || '/' || branch)` and records the origin in
`assertions.branch_origin_id`, so merge reads it by index), so the target's closures
hold against stale copies. A Postgres branch made before origins were recorded is
resolved once on its first merge and recorded (`branches.copy_origins_recorded`):
md5 copy ids, then the random-id copies of still older branches, matched one-to-one
on the content `branch()` copied verbatim (they were inserted with the branch row,
so `recorded_time = created_at`). A copy an older merge already cloned keeps
landing on its clone.

An upsert never touches another branch's row. Local and Sqlite key rows by branch;
on Postgres, where ids are global, an id held by another branch names this
branch's own row: its copy of that row (Sqlite does the same through
`branch_copies`), else a new row with the copy id `branch()` would have given it,
which a merge back lands on the original as Local's shared id does. An id held by
another tenant is refused.

Re-upserting an existing id replaces the stored row's content on all three
engines (Postgres's `ON CONFLICT (id)` sets every column Sqlite's update sets),
except that a stale copy never clears a stored end or closed status
(`hold_assertion_closure`) and every upsert first drops citations, quotes and spans
taken from evidence tombstoned on the target branch (`strip_erased_citations`;
with no live source left the row becomes forget's dependency-erased tombstone).
`upsert_assertion(..., reopen=True)` records the closure it cleared in
`calibration.reopened_closure` (later upserts keep the last marker); a merge carries
that reopen only while the target still holds exactly that closure and has not
already taken the same reopen (`merge_carries_reopen`), so a closure the target
made after the branch forked or reopened is kept, even an identical re-closure.
The marker records when (`reopened_at`); a merge carrying the branch's reopen keeps
the branch's marker. The other way round, a stale branch copy never re-closes a row
the target reopened after the branch forked: while the copy holds exactly the
reopened closure and never saw that reopen, it takes the target's open state
(`keep_target_reopen`, all merges, fork time = the branch's `created_at`). A
closure the branch made after its fork differs from it and still merges. Markers
written before `reopened_at` existed carry no time and keep the old behaviour.

The other derived writers apply the same rule on all three engines. `add_relation`
drops cids tombstoned on its branch (`strip_erased_relation_sources`); an edge with
no live source left, or one whose stored row forget already scrubbed, is written as
forget's expired `[erased]` tombstone. A merge drops those cids from each incoming
edge and skips an edge with none left, so a branch forked before an erasure cannot
bring it back. `observation_upsert` lands an observation citing a tombstoned cid as
forget's retracted `[erased]` blank, and `save_mental_model_record` saves a model
citing one stale with no answer (version as requested). The tenant-wide writers check
tombstones on `main`: `add_preference` drops erased cids and, with none left, stores
forget's retracted `[erased]` blank; `register_entity` drops them and, when every cid
it cites is erased, writes nothing and returns `{}`. The MCP `profile_add` refuses
an entry citing evidence erased on every branch. Knowledge pages, working memory,
intentions and learning records already refuse erased sources at write time.
Once no branch holds an erased cid, the MCP/CLI `forget` also drops runtime gate cases
(Local/SQLite `RuntimeState`, Postgres `PostgresRuntimeState` and its `eval_cases`
mirror) whose expected answer was in the erased words and is in no live evidence of any
tenant (synthetic cases and answers under four characters are never matched), and
reports their ids as `dropped_gate_cases`. `residue-cleanup` (dry run by default) counts
older ones as `erased_gate_cases`: a tombstone keeps only its content address, so it
matches a case whose answer or query was a source's whole text.

The MCP `confirm` tool is backend-agnostic: it promotes the proposal branch, then
resolves the caller's submitted id through `assertion_id_map` and returns the
envelope `{"id", "source_id", "confirmed_id", "branch", "into", "merge",
"security"}`, where `confirmed_id == merge.assertion_id_map[source_id]` and `merge`
is the full `MergeReport.to_dict()`. Resolution **fails closed**: if the merge
produced no non-blank string mapping for the requested source, `confirm` raises
rather than fabricate an identity. `tests/test_shared_engine_contract.py` and the
per-engine parity suites pin this `confirmed_id` equivalence across
Local/Postgres/Sqlite.

## Signed deletion manifest

The signed-deletion subsystem (`src/mnemosyne/deletion.py` `DeletionCoordinator`
plus `src/mnemosyne/deletion_manifest.py`) is engine-agnostic — it wraps whatever
`MemoryEngine` it is constructed with and is exercised by
`tests/completion/security/test_deletion_residue.py`. It is **distinct** from the
engine `forget(...)` erasure method (the `ErasureMode` / `deletion_log` path exposed
by the CLI/MCP `forget` surface); the signed manifest has no CLI subcommand or MCP
tool. When the engine is served by a `MemoryTools` facade (or one is passed as
`tools=`), the coordinator erases through the facade's `forget`, so the payload is
shredded and the store's backups are scrubbed; a bare engine gets `engine.forget`.

`DeletionCoordinator.delete(...)` is idempotent on `operation_id`, requires a
verified `SessionIdentity`, tenant/user ownership, an authorized destructive write
role (`policy.authorize_write("deletion.hard_delete_legal", identity.role, …)`, one
of the four `WriteRole`s) carrying a `requested_by_role == "legal"` request field, and
`hard_delete_legal` mode, and drives a forward-only, resumable saga whose durable
per-surface receipts are journalled by an `SQLiteDeletionLedger` (WAL +
`synchronous=FULL` + POSIX `flock` + CAS `revision`). Custody-bearing values are
replaced by keyed-HMAC `opaque:<hex>` tokens.

**Verify contract.** `verify_deletion_manifest(manifest) -> {"complete", "errors"}`
is a *semantic* verifier that never raises. It fails closed unless the manifest:
uses `schema == "mnemosyne.deletion_manifest.v1"` with no unknown/missing fields;
carries no canary material, no `://` source URIs, and no raw hashes, with custody
nesting `≤ 32`; has opaque `tenant_ref` / `user_scope` / `reason`; has
`operation_id` a UUID with `request_id == operation_id` (identity linkage);
`requested_at <= completed_at`; `mode == "hard_delete_legal"` with
`requested_by_role == "legal"`; `branch_scope ∈ {main, all}`; `policy.version ==
"w2"`; a durable positive `fence`; full `surfaces ⇄ stores ⇄
policy.required_surfaces` coverage set-equality with no duplicate labels; every
surface `verified_removed` with `residue_probe == 0`, `state == "verified"`,
`backend == "synthetic"`, and matching durability checkpoints; a zero-residue
summary (`cascade_percent == 100`, `recoverable_residue_count == 0`,
`cross_tenant_mutations == 0`); and `retention_exceptions == []`.
`verify_signed_deletion_manifest(manifest_path, public_key_path)` additionally
requires a valid detached **Ed25519** collector signature (`evidence_signing.py`,
`mnemosyne.evidence_signature.v1`) *and* rebinds it to the exact bytes it verifies
via a `manifest_sha256` TOCTOU check; `complete` is true only when both signature
and semantics pass. `write_signed_deletion_manifest` refuses to sign a semantically
incomplete manifest.

## Legacy evidence-CID compatibility

New ledger writes use subject-scoped evidence CIDs. On all three engines, the
erased-evidence replay guard also recognizes the former unscoped CID shape so a
legacy tombstone cannot be bypassed by replaying its content. This compatibility
is limited to erased-replay detection: a live legacy unscoped row does not
deduplicate or replace a new subject-scoped write for a different user.

Optional `Evidence.document_segment_id` adds an owner-scoped segment-generation
identity while preserving the legacy payload when absent. Native engines also
expose a narrow `source_transaction` context for atomic append/read/metadata/
erasure groups. See [source transaction semantics and limitations](source-transactions.md).
Atomic document revisions built on these primitives are described in
[document revisions](document-revisions.md).

## Phase 0 substrate implementation mapping

This historical substrate mapping records the Local/Postgres scope verified at
Phase 0 completion. It is not the complete current engine inventory; the
three-engine prospective and working-memory mapping follows it.

| Capability | LocalMemoryEngine (`src/mnemosyne/engine.py`) | PostgresEngine (`src/mnemosyne/postgres_engine.py`) |
|---|---|---|
| (a) ledger | `LocalMemoryEngine.append_evidence` | `PostgresEngine.append_evidence` — CID-keyed `INSERT INTO evidence` |
| (g) branch | `LocalMemoryEngine.branch` / `LocalMemoryEngine.discard` | `PostgresEngine.branch` / `PostgresEngine.discard` — row copies of `evidence` and `assertions` into the new branch |
| (h) as-of | `LocalMemoryEngine.as_of` | `PostgresEngine.as_of` — bitemporal SQL over `assertions` (`valid_from`/`valid_to` window) |
| (i) cached graph | `mnemosyne.retrieval.GraphSignalCache` (app-side `put`/`fast_signal`); `LocalMemoryEngine.graph_ppr` accepts `use_cache` for contract shape but always computes live | `PostgresEngine.graph_ppr(use_cache=True)` → `PostgresEngine._read_graph_ppr_cache` over the `graph_ppr_cache` table (`_ensure_graph_ppr_cache_schema`) |
| (j) queue | `mnemosyne.queue.InProcessQueue` (in-memory `enqueue`/`lease`/`complete`/`fail`) | `mnemosyne.queue.PostgresQueue` (durable leases, same surface — also defined in `src/mnemosyne/queue.py`) |

## Memory-plane implementation mapping

| Capability | LocalMemoryEngine (`src/mnemosyne/engine.py`) | PostgresEngine (`src/mnemosyne/postgres_engine.py`) | SqliteEngine (`src/mnemosyne/sqlite_engine.py`) |
|---|---|---|---|
| (k) prospective memory | `schedule_intention` / `update_intention` / `cancel_intention` / `list_intentions` / `evaluate_due_intentions` | `schedule_intention` / `update_intention` / `cancel_intention` / `list_intentions` / `evaluate_due_intentions` | `schedule_intention` / `update_intention` / `cancel_intention` / `list_intentions` / `evaluate_due_intentions` |
| (l) working memory | `put_working` / `get_working` / `list_working` / `expire_working` | `put_working` / `get_working` / `list_working` / `expire_working` | `put_working` / `get_working` / `list_working` / `expire_working` |
