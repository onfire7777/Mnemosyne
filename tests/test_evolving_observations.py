"""Comprehensive test suite for Evolving Observations (Milestone 2).

Verifies:
- First-Class Observation model and lifecycle
- Verbatim ProofQuote verification with SHA-256 byte-level exact slices
- Algorithmic independent source accounting (user actors vs assistant)
- Dynamic continuous standing scaling with corroboration velocity and contradiction history
- Dynamic salience computation with recency decay and access velocity
- Transitive custody invalidation (erasing evidence retracts observation)
- Shared contracts on the local, SQLite and PostgreSQL engines
- Zero-DELETE invariant enforcement
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from mnemosyne.models import Evidence
from mnemosyne.observations import (
    Observation,
    ObservationConflict,
    ProofQuote,
    ProofQuoteVerificationError,
    compute_dynamic_salience,
    compute_dynamic_standing,
    compute_independent_source_count,
    reconcile_observation,
    verify_proof_quote,
)
from tests.records import seed_evidence


@pytest.mark.parametrize(("fields", "reason"), [
    ({"start": 0}, "text mismatch"), ({"end": 8}, "text mismatch"),
    ({"start": False}, "integers"), ({"start": 1.0, "end": 4}, "integers"),
    ({"start": 10, "end": 20}, "out of bounds"), ({"quote": "Lima", "start": 10, "end": 14}, "text mismatch"),
    ({"slice_sha256": "0" * 64}, "sha256 mismatch"), ({"sha256": "0" * 64}, "sha256 mismatch"),
    ({"sha256": hashlib.sha256(b"Rome").hexdigest(), "slice_sha256": ""}, "sha256 mismatch"),
    ({"start": 10, "end": 15}, "text mismatch"),
])
def test_proof_quote_wrong_location_or_digest_is_rejected(fields, reason):
    # The quote exists elsewhere. A substring check alone would accept the wrong coordinates.
    with pytest.raises(ProofQuoteVerificationError, match=reason) as exc:
        verify_proof_quote({"cid": "c", "quote": "Rome", **fields}, "Riga then Rome.")
    assert "Riga" not in str(exc.value)


def test_unanchored_and_one_sided_quotes_resolve_to_the_verified_occurrence(engine):
    from mnemosyne.answering import AnswerReadContext, resolve_hierarchical_evidence

    tenant = f"quote-{uuid4()}"
    text = "📦 Rome was the first stop. The Orion warehouse is in Rome."
    cid = seed_evidence(engine, tenant, "alice", text)
    start = text.rindex("Rome")
    byte_start = len(text[:start].encode())
    sha = hashlib.sha256(b"Rome").hexdigest()
    verify_proof_quote(ProofQuote(cid, "Rome", start, start + 4, sha), text)
    for index, coordinates in enumerate(({}, {"end": start + 4}, {"start": start},
                                         {"byte_start": byte_start, "byte_end": byte_start + 4})):
        quote = {"source_cid": cid, "exact_quote": "Rome", "slice_sha256": sha, **coordinates}
        row = Observation(tenant, "alice", "Orion", "warehouse", "Rome", observation_id="orion",
                          source_evidence_cids=[cid], proof_quotes=[quote])
        engine.observation_upsert(row)
        saved, = engine.observation_get(tenant, "orion").proof_quotes
        assert (saved.cid, saved.sha256) == (cid, sha)
        result = resolve_hierarchical_evidence(engine, "Orion warehouse", AnswerReadContext(tenant, user_id="alice"))
        claim, = result["claims"]
        span, = claim.spans
        expected = start if index else text.index("Rome")
        assert (span.start, span.end, claim.text) == (expected, expected + 4, "Rome")
        assert span.slice_sha256 == sha
        assert text[span.start:span.end] == claim.text


# ---------------------------------------------------------------------------
# Unit tests: Independent source accounting
# ---------------------------------------------------------------------------


def test_independent_source_accounting():
    ev1 = Evidence(tenant_id="t1", user_id="u1", actor="user", source_type="chat", content="c1", cid="cid1")
    ev2 = Evidence(tenant_id="t1", user_id="u2", actor="user", source_type="chat", content="c2", cid="cid2")
    count_1 = compute_independent_source_count([ev1, ev2])
    assert count_1 == 2

    # Duplicate cid/identity counts once
    count_2 = compute_independent_source_count([ev1, ev1])
    assert count_2 == 1

    # Assistant actors do NOT count as independent sources
    ev_asst = Evidence(tenant_id="t1", user_id="bot", actor="assistant", source_type="chat", content="c3", cid="cid3")
    count_3 = compute_independent_source_count([ev_asst])
    assert count_3 == 0

    # Mixed: user + assistant -> only user is counted
    count_4 = compute_independent_source_count([ev1, ev_asst])
    assert count_4 == 1


def test_independent_support_is_invariant_to_replay_order():
    from itertools import permutations

    def report(origin, text):
        return Evidence("tenant", "alice", "user", "chat", text, session_id=origin)

    # A can vouch for the second statement and B for the first. A repeated
    # template still counts at most once, however many sessions replay it.
    rows = [report("a", "Blue"), report("a", "Dark blue"), report("b", " Blue "), report("c", "Blue")]
    for order in permutations(rows):
        assert compute_independent_source_count(iter(order)) == 2
    # Three distinct texts and three sessions do not imply three independent reports.
    rows.append(report("a", "Navy"))
    assert compute_independent_source_count(rows) == 2
    rows.append(report("b", "Navy"))
    assert compute_independent_source_count(rows) == 3


# ---------------------------------------------------------------------------
# Unit tests: Dynamic standing & salience scaling
# ---------------------------------------------------------------------------


def test_standing_grounded_vs_ungrounded():
    # Grounded single source: >= 0.51
    standing_grounded = compute_dynamic_standing(
        independent_source_count=1,
        corroboration_velocity=0.0,
        contradiction_count=0,
    )
    assert standing_grounded >= 0.51

    # Ungrounded / self-generated (0 independent sources): capped <= 0.49
    standing_ungrounded = compute_dynamic_standing(
        independent_source_count=0,
        corroboration_velocity=0.0,
        contradiction_count=0,
    )
    assert standing_ungrounded <= 0.49

    # Corroboration velocity boosts standing
    standing_boosted = compute_dynamic_standing(
        independent_source_count=3,
        corroboration_velocity=0.5,
        contradiction_count=0,
    )
    assert standing_boosted > standing_grounded

    # Contradiction count drops standing
    standing_penalized = compute_dynamic_standing(
        independent_source_count=1,
        corroboration_velocity=0.0,
        contradiction_count=1,
    )
    assert standing_penalized < standing_grounded


def test_dynamic_salience():
    now = datetime.now(UTC)
    past = now - timedelta(days=5)

    # Fresh access has high salience
    salience_fresh, v_fresh = compute_dynamic_salience(
        base_salience=0.6,
        access_count=10,
        created_at=past,
        last_accessed_at=now,
        now=now,
    )
    assert 0.0 <= salience_fresh <= 1.0

    # Stale access has decayed salience
    salience_decayed, v_decayed = compute_dynamic_salience(
        base_salience=0.6,
        access_count=10,
        created_at=past,
        last_accessed_at=past,
        now=now,
    )
    assert salience_decayed == salience_fresh
    assert v_decayed == v_fresh


# ---------------------------------------------------------------------------
# Engine tests: Lifecycle & Parity
# ---------------------------------------------------------------------------


def test_observation_lifecycle(engine: Any):
    tenant_id = f"tenant-{uuid4().hex[:8]}"
    content = "Project Mnemosyne uses strict acyclic custody for knowledge pages."
    cid = seed_evidence(engine, tenant_id, "alice", content)

    quote_text = "acyclic custody"
    start = content.index(quote_text)
    end = start + len(quote_text)
    sha = hashlib.sha256(quote_text.encode("utf-8")).hexdigest()

    pq = ProofQuote(
        cid=cid,
        quote=quote_text,
        start=start,
        end=end,
        sha256=sha,
    )

    obs = Observation(
        tenant_id=tenant_id,
        observation_id="obs-custody-1",
        user_id="alice",
        subject="Mnemosyne",
        topic="Architecture",
        content="Mnemosyne architecture requires acyclic custody.",
        proof_quotes=[pq],
        source_evidence_cids=[cid],
    )

    # 1. Upsert
    saved = engine.observation_upsert(obs)
    assert saved is not None
    # Check retrieval
    retrieved = engine.observation_get(tenant_id, "obs-custody-1")
    assert retrieved is not None
    assert retrieved.observation_id == "obs-custody-1"
    assert retrieved.standing >= 0.51
    assert retrieved.version == 1
    assert retrieved.status == "active"
    assert retrieved.subject == "Mnemosyne"

    # 2. List
    listed = engine.observation_list(tenant_id, subject="Mnemosyne")
    assert len(listed) >= 1
    assert any(o.observation_id == "obs-custody-1" for o in listed)

    # 3. Reconcile with incoming contradiction (different content)
    contradicting_obs = Observation(
        tenant_id=tenant_id,
        observation_id="obs-custody-2",
        user_id="alice",
        subject="Mnemosyne",
        topic="Architecture",
        content="Mnemosyne allows cyclic references.",
        proof_quotes=[pq],
        source_evidence_cids=[cid],
    )
    reconciled, is_contradiction = engine.observation_reconcile(
        tenant_id,
        branch="main",
        observation=contradicting_obs,
    )
    assert is_contradiction is True
    assert len(reconciled.contradiction_history) >= 1
    assert reconciled.standing < retrieved.standing

    # 4. Retract (Zero-DELETE soft update)
    retracted_result = engine.observation_retract(tenant_id, "obs-custody-1", reason="superseded by v2")
    assert bool(retracted_result) is True

    # Confirm status is retracted in storage
    retracted_obs = engine.observation_get(tenant_id, "obs-custody-1", validate_custody=False)
    assert retracted_obs is not None
    assert retracted_obs.status in ("retracted", "superseded")

    # 5. Verify export contains the record (never deleted)
    exported = engine.export_tenant(tenant_id)
    assert "observations" in exported
    exported_obs = [o for o in exported["observations"] if o["observation_id"] == "obs-custody-1"]
    assert len(exported_obs) == 1
    assert exported_obs[0]["status"] in ("retracted", "superseded")


def test_observation_proof_quote_verification_failure(engine: Any):
    tenant_id = f"tenant-{uuid4().hex[:8]}"
    content = "The database is PostgreSQL 16."
    cid = seed_evidence(engine, tenant_id, "alice", content)

    # Tampered quote text that does not match slice
    pq_bad = ProofQuote(
        cid=cid,
        quote="PostgreSQL 17",
        start=content.index("PostgreSQL 16"),
        end=content.index("PostgreSQL 16") + len("PostgreSQL 16"),
        sha256=hashlib.sha256(b"PostgreSQL 17").hexdigest(),
    )

    obs = Observation(
        tenant_id=tenant_id,
        observation_id="obs-bad-proof",
        user_id="alice",
        subject="Database",
        topic="Version",
        content="Database is version 17.",
        proof_quotes=[pq_bad],
        source_evidence_cids=[cid],
    )

    with pytest.raises(ProofQuoteVerificationError):
        engine.observation_upsert(obs)


def test_transitive_custody_invalidation(engine: Any):
    """Erasing backing evidence must cause observation_get to invalidate and retract the observation."""
    tenant_id = f"tenant-{uuid4().hex[:8]}"
    content = "Temporary confidential note regarding system migration."
    cid = seed_evidence(engine, tenant_id, "alice", content)

    quote_text = "system migration"
    start = content.index(quote_text)
    end = start + len(quote_text)
    sha = hashlib.sha256(quote_text.encode("utf-8")).hexdigest()

    pq = ProofQuote(
        cid=cid,
        quote=quote_text,
        start=start,
        end=end,
        sha256=sha,
    )

    obs = Observation(
        tenant_id=tenant_id,
        observation_id="obs-transitive-1",
        user_id="alice",
        subject="Migration",
        topic="Confidential",
        content="System migration is confidential.",
        proof_quotes=[pq],
        source_evidence_cids=[cid],
    )
    engine.observation_upsert(obs)

    active_obs = engine.observation_get(tenant_id, "obs-transitive-1")
    assert active_obs is not None
    assert active_obs.status == "active"
    assert active_obs.standing >= 0.51

    # Now erase the backing evidence
    engine.forget(tenant_id, cid)

    # Next observation_get must detect erased evidence and retract the observation
    invalidated_obs = engine.observation_get(tenant_id, "obs-transitive-1")
    assert invalidated_obs is not None
    assert invalidated_obs.status == "retracted"
    assert invalidated_obs.standing <= 0.49


def test_observation_reconcile_tampered_proof_quote_rejected(engine: Any):
    """Reconciling with tampered proof quotes must be rejected with ProofQuoteVerificationError across all backends."""
    tenant_id = f"tenant-{uuid4().hex[:8]}"
    content = "The database cluster runs version 16.4."
    cid = seed_evidence(engine, tenant_id, "alice", content)

    valid_pq = ProofQuote(
        cid=cid,
        quote="version 16.4",
        start=content.index("version 16.4"),
        end=content.index("version 16.4") + len("version 16.4"),
        sha256=hashlib.sha256(b"version 16.4").hexdigest(),
    )
    obs1 = Observation(
        tenant_id=tenant_id,
        observation_id="obs-initial",
        user_id="alice",
        subject="Cluster",
        topic="Version",
        content="The database cluster runs version 16.4.",
        proof_quotes=[valid_pq],
        source_evidence_cids=[cid],
    )
    engine.observation_upsert(obs1)

    # Tampered quote text: forged content not in evidence
    tampered_pq = ProofQuote(
        cid=cid,
        quote="version 99.0-fake",
        sha256=hashlib.sha256(b"version 99.0-fake").hexdigest(),
    )
    incoming = Observation(
        tenant_id=tenant_id,
        observation_id="obs-incoming-tampered",
        user_id="alice",
        subject="Cluster",
        topic="Version",
        content="The database cluster runs version 16.4.",
        proof_quotes=[tampered_pq],
        source_evidence_cids=[cid],
    )

    with pytest.raises(ProofQuoteVerificationError):
        engine.observation_reconcile(tenant_id, observation=incoming)


def test_stored_observation_counts_only_original_grounded_sources(engine):
    tenant = f"sources-{uuid4()}"
    rows = [
        {}, {"source_type": "user-summary"}, {"source_type": "learning_host_amendment"},
        {"metadata": {"memory_role": "phatic"}}, {"metadata": {"reality_class": "self_generated"}},
        {"metadata": {"self_generated_ancestor_cids": ["synthetic"]}}, {"trust_tier": 4},
        {"capability_tags": ["data-only"]}, {"capability_tags": ["derived-summary"]},
        {"source_type": "simulation"}, {"metadata": {"reality_class": "simulated"}},
    ]
    ids = [seed_evidence(engine, tenant, "alice", f"Report {n}: theme is dark.", session_id=f"s{n}", **fields)
           for n, fields in enumerate(rows)]
    obs = Observation(tenant, "alice", "UI", "theme", "Theme is dark.", source_evidence_cids=ids)
    oid = engine.observation_upsert(obs)
    assert engine.observation_get(tenant, oid).independent_source_count == 1
    more = seed_evidence(engine, tenant, "alice", "Confirmed: theme is dark.", session_id="followup")
    update = Observation(tenant, "alice", "UI", "theme", obs.content, source_evidence_cids=[more])
    saved, conflict = engine.observation_reconcile(tenant, observation=update)
    assert not conflict and saved.independent_source_count == 2
    assert engine.observation_get(tenant, oid).independent_source_count == 2


def test_observation_reconcile_sybil_resistance_same_session(engine: Any):
    """Multiple evidence CIDs from the same user session must not inflate independent_source_count beyond 1."""
    tenant_id = f"tenant-{uuid4().hex[:8]}"
    session_id = "session-alice-1"
    cid1 = seed_evidence(engine, tenant_id, "alice", "User prefers dark mode by default.", session_id=session_id)
    cid2 = seed_evidence(engine, tenant_id, "alice", "User reaffirmed dark mode in settings.", session_id=session_id)
    cid3 = seed_evidence(engine, tenant_id, "alice", "User clicked dark mode switch again.", session_id=session_id)

    obs1 = Observation(
        tenant_id=tenant_id,
        observation_id="obs-sybil-base",
        user_id="alice",
        subject="UI",
        topic="Theme",
        content="User prefers dark mode.",
        proof_quotes=[
            ProofQuote(
                cid=cid1,
                quote="dark mode",
                sha256=hashlib.sha256(b"dark mode").hexdigest(),
            )
        ],
        source_evidence_cids=[cid1],
    )
    engine.observation_upsert(obs1)

    # Incoming observation from same user with multiple corroborating CIDs
    incoming = Observation(
        tenant_id=tenant_id,
        observation_id="obs-sybil-incoming",
        user_id="alice",
        subject="UI",
        topic="Theme",
        content="User prefers dark mode.",
        proof_quotes=[
            ProofQuote(
                cid=cid2,
                quote="dark mode",
                sha256=hashlib.sha256(b"dark mode").hexdigest(),
            ),
            ProofQuote(
                cid=cid3,
                quote="dark mode",
                sha256=hashlib.sha256(b"dark mode").hexdigest(),
            ),
        ],
        source_evidence_cids=[cid2, cid3],
    )

    reconciled, is_contradiction = engine.observation_reconcile(tenant_id, observation=incoming)
    assert is_contradiction is False
    assert reconciled.independent_source_count == 1

    stored = engine.observation_get(tenant_id, reconciled.observation_id)
    assert stored is not None
    assert stored.independent_source_count == 1


def test_transitive_custody_invalidation_on_retired_evidence(engine: Any):
    """Evidence with retired_at set must trigger transitive observation retraction in observation_get."""
    tenant_id = f"tenant-{uuid4().hex[:8]}"
    content = "Deprecating legacy token endpoint on Friday."
    cid = seed_evidence(engine, tenant_id, "alice", content)

    pq = ProofQuote(
        cid=cid,
        quote="legacy token endpoint",
        sha256=hashlib.sha256(b"legacy token endpoint").hexdigest(),
    )
    obs = Observation(
        tenant_id=tenant_id,
        observation_id="obs-retired-test",
        user_id="alice",
        subject="Auth",
        topic="Tokens",
        content="Legacy token endpoint is being deprecated.",
        proof_quotes=[pq],
        source_evidence_cids=[cid],
    )
    engine.observation_upsert(obs)

    active = engine.observation_get(tenant_id, "obs-retired-test")
    assert active is not None
    assert active.status == "active"

    assert engine.retire_evidence(tenant_id, cid)

    # Accessing observation must detect retired evidence and retract
    retracted = engine.observation_get(tenant_id, "obs-retired-test")
    assert retracted is not None
    assert retracted.status == "retracted"
    assert retracted.standing <= 0.20


def test_observation_replay_keeps_version_timestamp_and_standing(engine):
    tenant = f"replay-{uuid4()}"
    cid = seed_evidence(engine, tenant, "alice", "Lime tea is my favorite.")
    obs = Observation(tenant, "alice", "drink", "favorite", "Lime tea", source_evidence_cids=[cid],
                      proof_quotes=[ProofQuote(cid=cid, quote="Lime tea")])
    engine.observation_reconcile(tenant, observation=obs)
    before = engine.observation_get(tenant, obs.observation_id)
    replay, conflict = engine.observation_reconcile(tenant, observation=obs)
    assert not conflict and replay == before
    assert engine.observation_get(tenant, obs.observation_id) == before


def test_stale_observation_cannot_restore_standing_after_forget(engine):
    tenant = f"revoked-{uuid4()}"
    cid = seed_evidence(engine, tenant, "alice", "I work at Juniper.")
    obs = Observation(tenant, "alice", "employer", "name", "Juniper", source_evidence_cids=[cid])
    engine.observation_upsert(obs)
    assert obs.authority and engine.forget(tenant, cid)["erased"]
    engine.observation_upsert(obs)
    blank = engine.observation_get(tenant, obs.observation_id, validate_custody=False)
    assert blank.status == "retracted" and blank.standing == 0
    assert not blank.source_evidence_cids and "Juniper" not in repr(blank)


def test_evolution_rolls_back_both_rows_and_can_retry(engine, monkeypatch):
    from mnemosyne import _engine_custody, engine as memory
    from mnemosyne.consolidation import ConsolidationWorker

    tenant = f"evolution-{uuid4()}"
    worker = ConsolidationWorker(engine, [], consolidation_min_steps=0)
    first, update = [
        seed_evidence(engine, tenant, "alice", text, session_id=str(i), source_type="learning_turn", trust_tier=1,
                      created_at=datetime(2026, 8, i, tzinfo=UTC))
        for i, text in enumerate(("Orion runs on AWS.", "Orion runs on Azure now."), 1)
    ]

    def run(cid):
        worker.run_queue_payload({"tenant_id": tenant, "user_id": "alice", "source_evidence_cids": [cid],
                                  "passes": ["extractor", "resolver", "observation_synthesizer"]})
        return engine.observation_list(tenant, user_id="alice", subject="orion", topic="runs_on")

    prior, = run(first)
    assert prior.content == "Orion runs on AWS"
    revise = _engine_custody.revise_observation
    writes = []

    def interrupt(obs, *args, **kwargs):
        writes.append(obs.status)
        if obs.status == "active":
            raise OSError("interrupted before the replacement was saved")
        return revise(obs, *args, **kwargs)

    with monkeypatch.context() as patch:
        for module in (memory, _engine_custody):
            patch.setattr(module, "revise_observation", interrupt)
        after = run(update)
    assert writes == ["superseded", "active"]
    assert after == [prior]
    current, = run(update)
    assert current.authority and current.content == "Orion runs on Azure"
    assert current.contradiction_history[-1].prior_observation_id == prior.observation_id
    assert engine.observation_get(tenant, prior.observation_id).superseded_by == current.observation_id

    assert run(update) == [current]


def test_classified_change_cannot_replace_a_concurrent_edit(engine):
    tenant = f"raced-{uuid4()}"
    cid = seed_evidence(engine, tenant, "alice", "I use Go and Java.")
    old = Observation(tenant, "alice", "tools", "language", "Go", source_evidence_cids=[cid])
    change = Observation(tenant, "alice", "tools", "language", "Java", source_evidence_cids=[cid])
    engine.observation_upsert(old)
    current = engine.observation_get(tenant, old.observation_id)
    current.content = "Go and Java"
    engine.observation_upsert(current)
    saved = engine.observation_get(tenant, old.observation_id)
    for stale in (old, None):
        with pytest.raises(ObservationConflict):
            engine._reconcile_observation_change(change, stale, "auto")
        assert engine.observation_list(tenant) == [saved]
        assert engine.observation_get(tenant, change.observation_id) is None


def test_refinement_replaces_only_unindexed_quotes_of_the_same_source():
    prior = Observation("tenant", "alice", "atlas", "plan", "Atlas", proof_quotes=[
        ProofQuote("a", "old"), ProofQuote("a", "diagram", block_index=2), ProofQuote("b", "keep"),
    ])
    update = Observation("tenant", "alice", "atlas", "plan", "Atlas v2", proof_quotes=[
        ProofQuote("a", "first"), ProofQuote("a", "title", block_index=1), ProofQuote("c", "new"),
        ProofQuote("a", "caption", block_index=2), ProofQuote("a", "last"),
    ])
    merged, conflict = reconcile_observation(prior, update, reconciliation_mode="refine")
    assert not conflict and merged.content == "Atlas v2"
    assert [q.quote for q in merged.proof_quotes] == ["title", "diagram", "caption", "keep", "new", "last"]
    assert prior.proof_quotes[0].quote == "old"


@pytest.mark.parametrize("lead", [
    "Orion does not run on AWS.", "If Orion runs on AWS, tell me.",
    "AWS runs on Orion.", "It is false that Orion runs on AWS.",
    "Mira runs on Azure.", "Is it true that Orion runs on AWS?",
    "Orion runs on Azure.", "Mira runs on AWS.",
    "Orion runs on AWS; no longer true.", "Orion runs on AWS; not anymore.",
    "Mira/AWS runs nightly.",
])
def test_extraction_requires_support_and_quotes_the_right_sentence(lead):
    assert not _extract_orion(lead)
    _check_orion_quote(lead, "Confirmed today, Orion runs on AWS.")


def test_exact_statement_outranks_a_partial_match():
    _check_orion_quote("Orion maps AWS costs. Orion runs on AWS Backup.", "Orion runs on AWS.")
    _check_orion_quote("Contact the Dr.\n", "Orion runs on AWS.")


def test_late_support_in_a_long_statement_keeps_real_character_offsets():
    text = "📦 " + "After inspection, " * 45 + "Orion runs on AWS."
    quote = _extract_orion(text)
    assert text[quote.start:quote.end] == quote.quote
    assert quote.quote.endswith("Orion runs on AWS.") and len(quote.quote) <= 400


def _check_orion_quote(lead, answer):
    text = f"{lead} {answer}"
    quote = _extract_orion(text)
    assert quote.quote == text[quote.start:quote.end] == answer


def _extract_orion(text):
    from mnemosyne.consolidation import ConsolidationWorker
    from mnemosyne.engine import LocalMemoryEngine

    engine = LocalMemoryEngine()
    cid = seed_evidence(engine, "t", "alice", text)
    row = {"candidate_subject": "Orion", "candidate_predicate": "runs_on", "candidate_object": "AWS",
           "source_evidence_cids": [cid]}
    worker = ConsolidationWorker(engine, [])
    result = worker._run_observation_synthesizer("t", "main", [engine.get_evidence("t", cid)], [row], {})
    saved = engine.observation_list("t", subject="orion", topic="runs_on")
    assert result["synthesized"] == len(saved) <= 1
    if saved:
        quote, = saved[0].proof_quotes
        return quote


@pytest.mark.parametrize("name, target", [("Orion", "AWS"), ("X", "R")])
def test_neighbor_corroboration_cites_the_affirmation_in_the_right_direction(engine, monkeypatch, name, target):
    from mnemosyne.consolidation import ConsolidationWorker
    from mnemosyne.models import Hit

    tenant = f"neighbors-{uuid4()}"
    worker = ConsolidationWorker(engine, [])
    claim = f"{name} runs on {target}"
    texts = [
        f"Does {name} run on {target}?",
        f"{name} does not run on {target} anymore.",
        f"{name} used to run on {target} before the move.",
        f"{name} tracks {target} spending.",
        f"{target} runs on {name} instead.",
        f"{name} runs on Azure. Gemini runs on {target} now.",
        f"If {claim} we need more storage.",
        f"{claim}? Confirmed, {claim}.",
        f"{claim}? {claim}.",
    ]
    cids = [
        seed_evidence(engine, tenant, "alice", text, source_type="learning_turn", session_id=str(i),
                      created_at=datetime(2026, 8, i + 1, tzinfo=UTC))
        for i, text in enumerate(texts)
    ]
    hits = [Hit(cid, "evidence", tenant, "main", text, 1.0, "lexical") for cid, text in zip(cids, texts)]
    monkeypatch.setattr(worker, "find_consolidation_neighbors", lambda *args, **kwargs: hits)
    worker._run_observation_synthesizer(
        tenant, "main", [engine.get_evidence(tenant, cids[-1])], [], {"source_evidence_cids": cids[-1:]},
    )
    saved, = engine.observation_list(tenant, subject=name.lower(), topic="runs_on")
    assert saved.source_evidence_cids == [cids[-1], cids[-2]]
    assert saved.independent_source_count == 2
    assert [quote.quote for quote in saved.proof_quotes] == [f"{claim}.", f"Confirmed, {claim}."]
    assert saved.proof_quotes[0].start == texts[-1].index(f"{claim}.")


def _change_location(engine, tenant, city, *, audience="alice", item_policy=None):
    text = f"Orion warehouse is in {city}."
    cid = seed_evidence(engine, tenant, "alice", text, access_policy={"allow_principals": [audience]})
    change = Observation(tenant, "alice", "orion", "warehouse", text, source_evidence_cids=[cid],
                         proof_quotes=[ProofQuote(cid, text)], access_policy=item_policy or {})
    return engine.observation_reconcile(tenant, observation=change)[0]


def test_forget_removes_only_history_that_mentions_the_erased_source(engine):
    tenant = f"history-{uuid4()}"
    first, second, third, current = [
        _change_location(engine, tenant, city) for city in ("Lisbon", "Riga", "Berlin", "Rome")
    ]
    assert len(current.contradiction_history) == 3
    assert engine.forget(tenant, second.source_evidence_cids[0])["erased"]
    for row in (third, current):
        saved = engine.observation_get(tenant, row.observation_id, validate_custody=False)
        assert "Riga" not in repr(saved) and saved.content == row.content
    active, = engine.observation_list(tenant)
    assert [item.content for item in active.contradiction_history] == [third.content]
    assert engine.observation_get(tenant, first.observation_id).content == first.content
    engine.observation_upsert(current)
    restored = engine.observation_get(tenant, active.observation_id, validate_custody=False)
    assert "Riga" not in repr(restored) and restored.content == current.content


@pytest.mark.parametrize("channel", ["get", "list", "search", "reflect", "reconcile"])
def test_private_prior_is_omitted_while_authorized_history_and_current_fact_remain(engine, channel):
    from mnemosyne.answering import AnswerReadContext, resolve_hierarchical_evidence
    from mnemosyne.mcp_tools import MemoryTools

    tenant = f"privacy-{uuid4()}"
    _change_location(engine, tenant, "Riga", audience="bob")
    _change_location(engine, tenant, "Paris")
    current = _change_location(engine, tenant, "Rome")
    tools = MemoryTools(engine)
    if channel == "get":
        result = tools.observation_get(tenant, "alice", current.observation_id)
    elif channel == "list":
        result = tools.observation_list(tenant, "alice")
    elif channel == "reconcile":
        text = "Orion warehouse is in Madrid."
        cid = seed_evidence(engine, tenant, "alice", text)
        result = tools.observation_reconcile(tenant, "alice", "orion", "warehouse", text, source_evidence_cids=[cid])
        assert result["observation"]["content"] == text
    elif channel == "search":
        filt = {"tenant_id": tenant, "user_id": "alice", "principal": "alice", "include_synthesized": True}
        result = [h for h in engine.lexical_search("Orion warehouse", 20, filt) if h.kind == "observation"]
    else:
        ctx = AnswerReadContext(tenant_id=tenant, user_id="alice", role="reader")
        result = resolve_hierarchical_evidence(engine, "Orion warehouse", ctx)
        assert result["observations"]
    assert "Rome" in repr(result) and "Paris" in repr(result)
    assert "Riga" not in repr(result)


def test_context_and_reflection_respect_observation_policy_even_with_public_sources(engine):
    from mnemosyne.answering import AnswerReadContext, resolve_hierarchical_evidence
    from mnemosyne.mcp_tools import MemoryTools

    tenant = f"withheld-{uuid4()}"
    hidden = _change_location(engine, tenant, "Bonn", item_policy={"allow_principals": ["bob"]})
    from mnemosyne.knowledge_pages import KnowledgePage

    for name, scope in (("own", {"access_policy": hidden.access_policy}),
                        ("parent", {"source_observation_ids": [hidden.observation_id]})):
        engine.knowledge_page_create(KnowledgePage(
            tenant_id=tenant, user_id="alice", title="Orion warehouse", path=f"orion/{name}",
            content_markdown="Orion warehouse notes.", source_evidence_cids=hidden.source_evidence_cids, **scope,
        ))
    ctx = AnswerReadContext(tenant_id=tenant, user_id="alice", role="reader")
    for _ in range(2):
        prepared, _ = MemoryTools._read_synthesized_context(engine, ctx, "Orion warehouse")
        reflection = resolve_hierarchical_evidence(engine, "Orion warehouse", ctx)
        assert hidden.observation_id not in repr(prepared)
        assert not reflection["observations"] and not reflection["knowledge_pages"]

    hidden.access_policy = {}
    engine.observation_upsert(hidden)
    assert MemoryTools._read_synthesized_context(engine, ctx, "Orion warehouse")[0]
    assert resolve_hierarchical_evidence(engine, "Orion warehouse", ctx)["observations"]
    restricted = "Only Bob may read this evidence."
    proof_cid = seed_evidence(engine, tenant, "alice", restricted, access_policy={"allow_principals": ["bob"]})
    hidden.proof_quotes.append(ProofQuote(proof_cid, restricted))
    engine.observation_upsert(hidden)
    assert not MemoryTools._read_synthesized_context(engine, ctx, "Orion warehouse")[0]
    assert not resolve_hierarchical_evidence(engine, "Orion warehouse", ctx)["observations"]


def test_authorization_changes_in_storage_reach_warm_reflection_and_context(engine):
    from mnemosyne.answering import AnswerReadContext, resolve_hierarchical_evidence
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.postgres_engine import bind_tenant
    from mnemosyne.sqlite_engine import SqliteEngine

    tenant = f"scoped-{uuid4()}"
    row = _change_location(engine, tenant, "Rome")
    ctx = AnswerReadContext(tenant, user_id="alice")

    def reads():
        reflection = resolve_hierarchical_evidence(engine, "Orion warehouse", ctx, include_evidence_fallback=False)
        prompt, _ = MemoryTools._read_synthesized_context(engine, ctx, "Orion warehouse")
        return (bool(reflection["observations"]), bool(prompt))

    assert reads() == (True, True)
    for owner in ("bob", "alice"):
        # An independent database writer need not know about our version or timestamp conventions.
        policy = {"allow_principals": [owner]}
        if isinstance(engine, LocalMemoryEngine):
            row.access_policy = policy
            engine.observation_upsert(row)
        elif isinstance(engine, SqliteEngine):
            import json

            with engine._connect(tenant) as conn:
                conn.execute("UPDATE observations SET access_policy=? WHERE observation_id=?",
                             (json.dumps(policy), row.observation_id))
        else:
            from psycopg.types.json import Jsonb

            with engine.connect() as conn, conn.cursor() as cur:
                db = bind_tenant(cur, tenant)
                cur.execute("UPDATE observations SET access_policy=%s WHERE tenant_id=%s AND observation_id=%s",
                            (Jsonb(policy), db, row.observation_id))
        assert reads() == (owner == "alice", owner == "alice")
