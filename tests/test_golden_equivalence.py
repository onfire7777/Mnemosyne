"""The engine must reproduce the legacy golden dumps exactly.

The fixtures in eval/perf/golden were dumped by eval/perf/golden_equivalence.py from main at
737a1ef8 - before the batch-scale engine work - under its deterministic runtime. Every gate
decision, the final main-branch state and the eval-query-batch output must stay byte for byte
the same; only branch bookkeeping (merged canaries, per-merge reinforce rows) is excluded, as the
harness documents.

synthetic-growth, synthetic-rails and synthetic-conflicts were re-dumped on 7 Oct 2026 from the
engine that made these deliberate changes (docs/recall-integrity-fixes-2026-10-07.md): a fact
cites only the evidence it came from, not the whole batch; name co-occurrence makes no fact;
search keeps relevance order (no U-curve). g0-write-gating was re-dumped on 5 Nov 2026 for one
deliberate change from codex/complete-ai-memory-prs: an erased source now stops extraction with
the reason source_evidence_unavailable, where it used to read candidate_extraction_not_configured
(rows[5], the erasure case); nothing else in that dump moved.

The three synthetic fixtures were refreshed again on 5 Nov 2026 for the integrated,
default-on learning stack, current retrieval rails, and corrected canary relation replay.
Thin/full branch outputs and independent repeated runs must agree before a refresh.
The harness authenticates encrypted audit payloads before normalizing internal ids;
it retains every payload field, envelope key id, and encryption timestamp. See
docs/learning-integration-validation.md for the scoped regression evidence.

The three synthetic fixtures were refreshed on 11 Nov 2026 for the deliberate changes of
9-10 Nov, after two regressions those changes introduced were fixed (a superseded fact merged
through a canary left its relation open on main, and a forget spanning several branches wiped
its own audit report). With both fixed, the set of open relations is the same as in the 5 Nov
dumps; what moved, and why:

* consolidated facts carry the owner of their sources, and a fact citing several sources
  depends on all of them, so forgetting one retracts and scrubs it instead of trimming it;
* a fact that is replayed already superseded or retracted takes no part in revision, so the
  per-merge ``supersede``/``trust_rejected`` audit rows and the duplicate closed relations
  those replays produced are gone;
* consolidation reports the hypotheses it reviewed.

g0-write-gating was not refreshed: it reproduces the 5 Nov dump once a consolidated fact that
revises an unowned fact continues that fact's lineage.

synthetic-growth and synthetic-conflicts were refreshed on 12 Nov 2026 for the deliberate
audit fixes of 11-12 Nov. Each movement was traced to its fix by replaying the fixes one by
one on the 11 Nov tree; no open relation, active fact or abstention changed. What moved, and why:

* the forgetter no longer treats a row without lifecycle metadata as 30 days old with
  importance 0.1, so fresh rows are no longer demoted to summary/gist tiers one per pass; each
  row instead gets its lifecycle (importance 0.5, verbatim tier), hence more forgetter
  ``update_evidence_metadata`` rows and slightly higher evidence activation;
* forget scrubs every relation it expires, the summary-gist links of the forgotten solo
  sources included, so those closed links become ``[erased]`` tombstones and merge with the
  other erased relation like the fact tombstones already did (conflicts: 39 -> 35 relations);
* the local lexical, hashing-vector, graph-seed, reranker and MMR stages score the question
  without function words, so "is"/"the" no longer pull in unrelated "X is Y" facts: hit
  order, kinds (assertion vs evidence), scores, grounding-floor rows and standing move, and a
  query answered by a single hit reports lower confidence (it counts hits) but still answers;
* the graph channel yields each neighbour's edge to the query entity, so ``graph_ppr``
  candidate counts grow; no hit changed;
* an automatic capture-batch job over one row no longer writes a gist of it (the two "Deal"
  gists and their links are gone), and forget drops the vector of the rows it erases.

synthetic-growth, synthetic-rails and synthetic-conflicts were refreshed on 16 Nov 2026 after
thin/full parity and repeated-run determinism checks passed (g0-write-gating was untouched):

* ``RetrievalResult.confidence`` uses monotone feature-calibrated logistic probability in
  ``calibration.py`` instead of the piecewise ``* 1.48`` multiplier;
* ``ConsolidationWorker`` defaults to ``ContextualEntityResolver`` and emits ``disambiguated_keys``,
  ``merge_count`` and ``merge_history`` in consolidation details.

The November 28 recovery refreshed growth, conflicts and write-gating after
exact thin/full agreement. Live consolidation now records observations and
contradictions, and two growth questions retrieve direct supporting evidence
that the interrupted baseline missed. The write-gating receipt also lists the
observation synthesizer among the skipped passes for data-only sources.

synthetic-growth and synthetic-conflicts were refreshed on 4 Dec 2026 for the deliberate
ranking changes of mem/pipeline-ranking, after exact thin/full agreement. Only query
retrieval output moved (no decision, state, open relation or abstention): the local
reranker scores its lexical half with candidate-pool BM25, evidence activation reads its
ledger time on a 60-day recency scale, and relations restating an assertion fold into it
(``fact_restatements_collapsed``).

synthetic-growth and synthetic-conflicts were refreshed on 4 Dec 2026 for the wh answer-type
slot in query support (thin/full outputs identical): "What colour is X?" and "Which city did X
visit?" no longer need the type noun in the evidence when a sentence about X names an instance,
so their support is pinned at the threshold. Only query-support scores and the derived
confidence moved; the conflicts colour question now answers instead of abstaining.

synthetic-growth and synthetic-conflicts were refreshed on 4 Dec 2026 for one deliberate
change: a forgetting pass keeps the stored lifecycle ``salience`` as its base value and
records its prediction as ``lifecycle.utility`` (it used to overwrite salience, inflating it
per pass). Only those two fields and the audit ids that hash them moved; thin/full and repeated
runs agreed, and no hit, standing multiplier, abstention or active fact changed.

On mem/integration both were re-dumped once more (thin/full and repeated runs identical) for the
union of the merged batches: the three refreshes above plus calibrated abstained confidence,
query support on untrimmed hit text, echo exclusion and identical-projection collapse.

On w3/belief-semantics both were re-dumped (thin/full identical) for one deliberate change:
trust tiers 0 and 1 form one revision band, so recency decides between the user's own
statements. In growth the tier-1 Dakar/Hanoi/Oslo updates now supersede the tier-0 Quito
instead of being trust_rejected, and forgetting the update that superseded Oslo reopens it
(reinstated_after_erasure); in conflicts the capture-batch gate now also lists candidate 5 as
a supersession-rate rejection, which renumbers some assertion ids. No active fact, query hit
text, score or abstention changed.

On w4/erasure-residue both were re-dumped once more for one deliberate erasure change (thin/full identical): a tombstone
keeps only structural metadata (``erased_metadata``), so the erased rows lose their ``lifecycle``,
``summary`` and ``derived_source_custody`` keys. Nothing else moved.

On int/g2 both were re-dumped once more (thin/full identical) for the union of the two refreshes
above plus two merged batches that had not re-dumped: w3/trust-provenance adds
``epistemic_class`` to hit metadata, and w3/erasure-derived adds ``retracted_observations`` /
``erased_knowledge_pages`` / ``reprojected_sources`` to forget results and reconciles branch
observations on merge, which opens 6 more contradictions in growth (13 -> 19).

On sw/cross-user-captures growth and conflicts were re-dumped (thin/full identical) for one
deliberate change: every capture is owner-scoped (``allow_principals`` = its user), whoever wrote
it, so the facts it grounds carry that principal too and their hashed ids and justification ids
move, and eval-query-batch rows now read as the corpus owner. Reading as the owner also lets
the owner-scoped consolidated observations and facts rank among the hits. No gate decision,
fact, open relation or abstention changed.
On sw/reader-providers the three synthetic fixtures were re-dumped (thin/full and a repeated run
identical) for one deliberate change: a consolidated fact's valid_from is the creation time of
its earliest source, not the moment the consolidation pass ran, so revision follows when values
were stated. In rails only validity timestamps moved. In growth the most recently stated
residence (Oslo) is now current instead of the one consolidated last; in conflicts the later
single-value rows ("Later N") now revise the earlier multi-value rows, and three conflicting values
stated in one row at one moment are contested instead of resolved by processing order. Hit order
and query-support scores moved with those facts; no abstention changed.

On mem/integration (sweep merge) growth and conflicts were re-dumped once more (thin/full and a
repeated run identical) for the union of both refreshes above plus sw/session-digests, whose
extractive summarizer keeps up to three verbatim sentences, so gist text and the gist evidence
ids that the summary-derived-gist links point at move, and sw/perf-leftovers, which indexes the
parts of snake_case predicates. Active facts, statuses and every non-gist open relation equal the
sw/reader-providers dumps; no abstention and no query's top hit text changed.

On fx/semantics growth was re-dumped (thin/full and a repeated run identical) for one deliberate
extraction fix: the deterministic fact extractor keeps a numbered name whole, so "Entity 5 lives
in Perth" is filed under "Entity 5", not "Entity". The 19 open contradictions were all false:
every numbered entity's residence and its observation chained under one subject ("entity") and
revised each other, the w3/erasure-derived merge reconcile only lengthening the chain. Now each
entity keeps its own current residence (28 -> 54 active facts) and nothing is contested
(19 -> 0 contradictions). No abstention changed; residence hits rank higher.

On cl/provenance-and-reports the three synthetic fixtures were re-dumped (thin/full identical) for one
deliberate change: every fact consolidation writes, owned or unowned, carries the provenance marker
``calibration.derived_by = "consolidation"``. With that one key stripped before canonicalisation, all four
scenarios in both canary modes reproduce the previous dumps exactly; only the content-hashed assertion labels
moved with it. No decision, hit, score, standing, abstention or open relation changed.

On the merge of every open line of work into one (7 Dec 2026) the three synthetic fixtures were
re-dumped after exact thin/full agreement and two identical repeated runs; g0-write-gating
reproduced unchanged. No assertion, relation, contradiction or query result moved. Two deliberate
changes from the memory-formation work moved the dumps:

* a canary branch is named by a hash of its candidate (``canary-<16 hex>``), not by the
  candidate's text, so ``merges[].from_branch`` and the rails' ``candidate_branch`` and
  ``rollback_branch`` changed; this is the only change in synthetic-rails;
* forget also blanks the subject and topic of an observation it retracts, in the row and in
  that observation's audit records (two audit rows each in growth and conflicts).

On 14 Dec 2026 we redacted the metadata patches of sources later forgotten in the same
tenant. The migration used only the saved fixtures. It changed three audit diffs and
their content labels (growth row 299, conflicts rows 303 and 304). Two independent
runs in each branch mode matched those exact results, including all retrieval scores.

A separate 14 Dec change weights confidence below the support threshold by evidence
quality. Only the three confidence values and their aliases changed for the four
abstentions at query indices 0, 2, 4 and 8 in synthetic-growth. An independent
calculation from the prior hits matched within two floating-point steps. Thin and full
runs matched exactly, including the original hit lists, decisions and stored state.

Erasure also clears the original source label on append. Following the later
forget receipts in the saved fixtures identified three sources and one derived
summary. Only their audit diffs and IDs changed (growth row 199 and conflicts
rows 284, 285 and 300). Two runs per branch mode matched those edits exactly.
Retrieval and unrelated records stayed identical.

On 15 Dec 2026 two scenarios gained independent reports for selected subjects.
Previously the three-character term filter let a different numbered subject count
as a second witness. Only a matching statement now qualifies. An atomic observation
change also adds one reconciliation audit event. The original synthetic-conflicts
replay with the audit change alone matched after accounting for that event. The
new scenarios retain single-source controls, successful and refused promotions,
revisions, erasure and cross-tenant isolation. Both branch modes must agree.

On 15 Dec 2026 the grounding counts in three queries were reconciled with the
existing per-source standing records in the fixtures. Previously the report
treated missing cached standing as zero. The expected rows were derived from
the original standing records and then compared to both branch modes. All
other fields, including the decision, hit order and abstention, matched.

On 17 Dec 2026 a merge stopped counting an unchanged copy as a new read
or transaction. The reference used full branches at 1a3b322c, restoring the
original timestamps after a replay if only those timestamps changed. Sorting
the same citations also preserved the last read. Across three scenarios this
corrected 114 access times and 28 transaction times, plus IDs derived from
the changed fields. The fourth fixture stayed identical. Two runs in each
branch mode matched the reference after the same JSON serialization.

To reproduce the original historical baseline, run

    python eval/perf/golden_equivalence.py dump --scenario NAME --src <737a1ef8 checkout>/src --out x.json
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from eval.perf.golden_equivalence import diff, run, scenario
from mnemosyne.canary_overlay import THIN_CANARIES_ENV

GOLDEN = Path(__file__).resolve().parents[1] / "eval" / "perf" / "golden"


def test_dump_rejects_a_receipt_assigned_to_the_wrong_tenant(tmp_path):
    from eval.perf.golden_equivalence import _main_state
    from mnemosyne.engine import LocalMemoryEngine

    path = tmp_path / "memory.json"
    with LocalMemoryEngine(store_path=path) as engine:
        for tenant in ("first", "second"):
            engine.branch("draft", tenant_id=tenant)
            engine.merge("draft", tenant_id=tenant)
    assert len(_main_state(path, "first")["merges"]) == 2
    store = json.loads(path.read_text(encoding="utf-8"))
    store["merge_log"][1]["tenant_id"] = "first"
    path.write_text(json.dumps(store), encoding="utf-8")
    with pytest.raises(AssertionError, match="merge owner"):
        _main_state(path, "first")


@pytest.mark.parametrize("thin", ["1", "0"], ids=["thin-canaries", "full-branches"])
@pytest.mark.parametrize("name", ["synthetic-growth", "synthetic-rails", "synthetic-conflicts", "g0-write-gating"])
def test_engine_reproduces_the_legacy_golden_dump(name: str, thin: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Both the thin-canary fast path and its MNEMOSYNE_THIN_CANARIES=0 fallback must be exact.
    monkeypatch.setenv(THIN_CANARIES_ENV, thin)
    expected = json.loads(gzip.decompress((GOLDEN / f"{name}.json.gz").read_bytes()))
    actual = json.loads(json.dumps(run(name), sort_keys=True))
    for dump in (expected, actual):
        dump.pop("engine_source", None)
    problems = diff(expected, actual)
    assert not problems, "golden dump drifted:\n" + "\n".join(problems)


@pytest.mark.parametrize("name", ["synthetic-growth", "synthetic-conflicts"])
def test_promotions_require_two_live_witnesses_to_the_same_statement(name):
    """Check the snapshots independently, using the plain sentences in the synthetic reports."""
    import re
    from collections import defaultdict

    saved = json.loads(gzip.decompress((GOLDEN / f"{name}.json.gz").read_bytes()))
    captures = []
    for action, result in zip(scenario(name, None)["steps"], saved["steps"], strict=True):
        if "forget" in action:
            batch, row = action["forget"]
            captures[batch][row] = None
        captures.append([] if "error" in result else list(action.get("capture", ())))
        witnesses = defaultdict(set)
        for rows in captures:
            for item in rows:
                if item:
                    for sentence in re.split(r"[.\n]", item["content"]):
                        key = item["tenant"], sentence.strip().casefold().removeprefix("the ")
                        witnesses[key].add(item["source_identity"])
        for job in result.get("consolidation", {}).get("jobs", ()):
            outcome = job["result"]
            for candidate in outcome["candidate_results"]:
                key = outcome["tenant_id"], candidate["candidate_id"].removeprefix("candidate-")
                assert candidate["promoted"] == (len(witnesses[key]) >= 2), key
    for tenant, state in saved["state"].items():
        for row in state["assertions"]:
            if row["status"] == "active":
                text = f"{row['subject']} {row['predicate']} {row['object']}".casefold()
                assert len(witnesses[tenant, text]) >= 2, (tenant, text)


@pytest.mark.parametrize("name", ["synthetic-growth", "synthetic-conflicts"])
def test_saved_grounding_reports_agree_with_source_authority(name):
    saved = json.loads(gzip.decompress((GOLDEN / f"{name}.json.gz").read_bytes()))
    for result in saved["queries"]["results"]:
        for report in (result["explanation"], result["search"]["explain"]):
            live = report["standing"]["hits"]
            floor = report["answer_grounding_floor"]
            for source, row in zip(live, floor["rows"], strict=True):
                assert row["hit_id"] == source["hit_id"]
                assert row["groundedness"] == source["groundedness"]
                assert row["standing_authority"] is source["authority"]
            expected = sum(h["authority"] and h["reality_class"] == "grounded" for h in live)
            assert floor["grounded_support_count"] == expected
            assert floor["grounded_support_fraction"] == round(expected / max(1, len(live)), 6)


def test_golden_fixtures_cover_decisions_state_and_retrieval() -> None:
    growth = json.loads(gzip.decompress((GOLDEN / "synthetic-growth.json.gz").read_bytes()))
    errors = [step["error"] for step in growth["steps"] if "error" in step]
    candidates = [
        candidate
        for step in growth["steps"]
        for job in (step.get("consolidation") or {}).get("jobs", [])
        for candidate in job["result"]["candidate_results"]
    ]
    assert errors and all("rejected semantic candidates" in error for error in errors)
    # Since 7 Oct 2026 a fact cites only its own source, so one stated once waits for
    # corroboration instead of riding in on batch membership (docs/recall-integrity-fixes-2026-10-07.md).
    awaiting = [c for c in candidates if not c["promoted"]]
    assert len(candidates) - len(awaiting) > 20
    assert all(
        case.startswith("fact_external_corroboration:") for c in awaiting for case in c["failed_cases"]
    ) and all(c["failed_cases"] for c in awaiting)
    assert growth["queries"]["count"] == 9
    assert growth["state"]["golden-a"]["assertions"] and growth["state"]["golden-b"]["assertions"]
    rails = json.loads(gzip.decompress((GOLDEN / "synthetic-rails.json.gz").read_bytes()))["result"]
    promoted = {rate: sum(c["promoted"] for c in rails[rate]["run"]["candidate_results"]) for rate in rails}
    assert promoted["0.0"] == 0 and promoted["1.0"] == 6 and 0 < promoted["0.5"] < 6
    conflicts = json.loads(gzip.decompress((GOLDEN / "synthetic-conflicts.json.gz").read_bytes()))
    statuses = [row["status"] for row in conflicts["state"]["golden-conflicts"]["assertions"]]
    assert {"active", "superseded", "retracted"} <= set(statuses)
    assert conflicts["state"]["golden-conflicts"]["relations"]
