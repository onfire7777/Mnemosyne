"""§7 #17 G-consol — consolidation uses evaluate_fact_external_corroboration.

Ends CID dual-standard: fact promote consumes Standing independent external
counts via the engine oracle + gate helper, not raw source_evidence_cid length.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from mnemosyne.consolidation import ConsolidationJob, ConsolidationWorker
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.gate import RegressionCase, evaluate_fact_external_corroboration
from mnemosyne.policy import OperatingPolicy
from tests.records import seed_evidence, sql_reads, trace_sql

TENANT = "tenant-g-consol"
USER = "user-g-consol"


def _evidence(engine: LocalMemoryEngine, content: str, *, source_type: str = "episode") -> str:
    return seed_evidence(
        engine, TENANT, USER, content,
        source_type=source_type, trust_tier=0, access_policy={"tenant": TENANT},
    )


def _job(cids: list[str], *, signature: str = "fact-sig") -> ConsolidationJob:
    return ConsolidationJob(
        tenant_id=TENANT,
        signature=signature,
        query="preferred database",
        candidate_subject="preferred database",
        candidate_predicate="is",
        candidate_object="Postgres",
        source_evidence_cids=list(cids),
    )


def _case() -> RegressionCase:
    return RegressionCase(
        id="case-postgres",
        signature="fact-sig preferred database",
        query="preferred database",
        expected_substring="Postgres",
        protected=True,
    )


def test_worker_default_floor_matches_policy_min_external() -> None:
    engine = LocalMemoryEngine()
    worker = ConsolidationWorker(engine, [_case()])
    policy = OperatingPolicy()
    assert worker.min_corroboration == policy.min_external_corroboration_for_fact == 2


def test_single_source_fails_closed_via_external_rail() -> None:
    engine = LocalMemoryEngine()
    cid = _evidence(engine, "The preferred database is Postgres.")
    worker = ConsolidationWorker(engine, [_case()])
    result = worker.run_job(_job([cid]))
    assert result.promoted is False
    assert any("fact_external_corroboration" in item for item in result.failed_cases)


def test_two_independent_grounded_sources_may_promote() -> None:
    engine = LocalMemoryEngine()
    cid_a = _evidence(engine, "The preferred database is Postgres.")
    cid_b = _evidence(engine, "Independent note: preferred database remains Postgres.", source_type="chat")
    worker = ConsolidationWorker(engine, [_case()])
    result = worker.run_job(_job([cid_a, cid_b]))
    assert result.promoted is True
    assert result.failed_cases == []


def test_unit_signals_use_engine_oracle_not_raw_cid_cardinality() -> None:
    """Self-generated multi-CID must not satisfy the external floor."""
    engine = LocalMemoryEngine()
    # Mark both as self_generated via metadata so independent oracle rejects them.
    cid_a = seed_evidence(
        engine, TENANT, USER, "I think the preferred database is Postgres.",
        actor="agent", source_type="self", trust_tier=0, metadata={"reality_class": "self_generated"},
        access_policy={"tenant": TENANT},
    )
    cid_b = seed_evidence(
        engine, TENANT, USER, "I still think preferred database is Postgres.",
        actor="agent", source_type="self", trust_tier=0, metadata={"reality_class": "self_generated"},
        access_policy={"tenant": TENANT},
    )
    worker = ConsolidationWorker(engine, [_case()])
    signals = worker._fact_unit_signals_for_job(_job([cid_a, cid_b]))
    assert signals["independent_corroboration_count"] == 0
    assert signals["self_generated_corroboration_count"] >= 1 or signals["reality_class"] != "grounded"
    verdict = evaluate_fact_external_corroboration(unit_signals=signals, policy=OperatingPolicy())
    assert verdict.allowed is False
    result = worker.run_job(_job([cid_a, cid_b], signature="self-echo"))
    assert result.promoted is False
    assert any("fact_external_corroboration" in item for item in result.failed_cases)


def test_candidate_carries_unit_signals_into_promotion_gate() -> None:
    """run_job must attach unit_signals so gate uses full policy floor (not transitional 1)."""
    engine = LocalMemoryEngine()
    cid_a = _evidence(engine, "The preferred database is Postgres.")
    cid_b = _evidence(engine, "Second source: preferred database is Postgres.", source_type="note")
    worker = ConsolidationWorker(engine, [_case()])
    signals = worker._fact_unit_signals_for_job(_job([cid_a, cid_b]))
    assert int(signals["independent_corroboration_count"]) >= 2
    result = worker.run_job(_job([cid_a, cid_b], signature="with-signals"))
    assert result.promoted is True


def test_unrelated_tenant_evidence_does_not_raise_external_count() -> None:
    """Review major: free-riding on unrelated grounded tenant evidence is forbidden."""
    engine = LocalMemoryEngine()
    _evidence(engine, "Completely unrelated astronomy fact about nebulae and quasars.")
    _evidence(engine, "Another unrelated note about cooking recipes and spices.")
    cid = _evidence(engine, "The preferred database is Postgres.")
    worker = ConsolidationWorker(engine, [_case()])
    signals = worker._fact_unit_signals_for_job(_job([cid]))
    assert signals["independent_corroboration_count"] < 2
    result = worker.run_job(_job([cid], signature="no-free-ride"))
    assert result.promoted is False
    assert any("fact_external_corroboration" in item for item in result.failed_cases)


def test_unlisted_confirmation_can_meet_the_floor() -> None:
    """An unlisted, independent confirmation of the same claim can meet the floor."""
    engine = LocalMemoryEngine()
    cid_a = _evidence(engine, "The preferred database is Postgres.")
    cid_b = _evidence(
        engine,
        "Independent confirmation: preferred database remains Postgres.",
        source_type="chat",
    )
    worker = ConsolidationWorker(engine, [_case()])
    # Job lists only one CID; related second capture should still raise independent count.
    signals = worker._fact_unit_signals_for_job(_job([cid_a]))
    assert signals["independent_corroboration_count"] >= 2
    result = worker.run_job(_job([cid_a], signature="related-dual"))
    assert result.promoted is True
    assert worker._corroboration_cids_for_job(_job([cid_a])) == [cid_a, cid_b]


def test_source_access_is_rechecked_without_per_witness_reads(engine, monkeypatch):
    from mnemosyne.postgres_engine import bind_tenant
    from mnemosyne.sqlite_engine import SqliteEngine

    tenant = f"witness-{uuid4()}"
    vector = [0.5, 0.25] * 512
    source, second = [
        seed_evidence(engine, tenant, USER, prefix + "preferred database is Postgres.", embedding=vector)
        for prefix in ("The ", "Confirmed: ")
    ]
    logs = [seed_evidence(engine, tenant, USER, f"{kind} says preferred database is Postgres.", source_type=kind)
            for kind in ("learning_tool_result", "learning_host_amendment")]
    job = _job([source])
    job.tenant_id = tenant
    worker = ConsolidationWorker(engine, [])

    def count():
        return worker._fact_unit_signals_for_job(job)["independent_corroboration_count"]

    def unexpected(*args, **kwargs):
        raise AssertionError("promotion fetched an individual witness or exported the whole tenant")

    monkeypatch.setattr(engine, "get_evidence", unexpected)
    monkeypatch.setattr(engine, "export_tenant", unexpected)
    with trace_sql(engine, tenant) as queries:
        assert count() == count() == 2
    if not isinstance(engine, LocalMemoryEngine):
        read, = sql_reads(queries, "evidence")
        projection = read.split(" from ", 1)[0].replace("null as embedding", "")
        assert "*" not in projection and "embedding" not in projection
    # Neither automatic discovery nor explicit citation may turn tool output into a witness.
    for cid in logs:
        job.source_evidence_cids.append(cid)
        assert not worker._corroboration_cids_for_job(job)
        job.source_evidence_cids.pop()
    full = {ev.cid: ev for ev in engine.main_evidence(tenant)}
    assert set(full) == {source, second, *logs}
    assert full[source].embedding == full[second].embedding == vector
    assert set(worker._local_corroboration_index(tenant)["tokens"]) == {source, second}
    if not isinstance(engine, LocalMemoryEngine):
        assert {ev.cid for ev in worker._main_sources(tenant)} == {source, second}
    policy = {"allow_principals": ["bob"]}
    if isinstance(engine, LocalMemoryEngine):
        # In-place policy changes need not bump a content revision.
        row = engine._evidence_row(tenant, "main", second)
        row.access_policy.update(policy)
        assert count() == 1
        row.access_policy.clear()
        assert count() == 2
    elif isinstance(engine, SqliteEngine):
        import json

        conn = engine._connect(tenant)
        for committed, pending, before in [({}, policy, 2), (policy, {}, 1)]:
            with conn:
                conn.execute("UPDATE evidence SET access_policy=? WHERE cid=?", (json.dumps(committed), second))
            assert count() == before
            conn.execute("BEGIN")
            try:
                conn.execute("UPDATE evidence SET access_policy=? WHERE cid=?", (json.dumps(pending), second))
                assert count() == 3 - before
            finally:
                conn.rollback()
            assert count() == before
    else:
        from psycopg.types.json import Jsonb

        for policy, expected in [(policy, 1), ({}, 2)]:
            with engine.connect() as conn, conn.cursor() as cur:
                db = bind_tenant(cur, tenant)
                cur.execute("UPDATE evidence SET access_policy=%s WHERE tenant_id=%s AND cid=%s",
                            (Jsonb(policy), db, bytes.fromhex(second)))
            assert count() == expected


def test_listing_an_unrelated_or_contradictory_source_cannot_confirm_a_claim(engine):
    tenant = f"promote-{uuid4()}"
    base = seed_evidence(engine, tenant, USER, "Atlas hosts Orion.")
    worker = ConsolidationWorker(engine, [])
    job = ConsolidationJob(tenant, "host", "Atlas", "Atlas", "hosts", "Orion", [base])
    for text in ("Atlas hosts Orion?", "Atlas does not host Orion.", "Orion hosts Atlas.",
                 "If Atlas hosts Orion, schedule an upgrade.", "That star is bright.",
                 "Atlas hosts Gemini.", "Gemini hosts Orion.", "It is false that Atlas hosts Orion."):
        other = seed_evidence(engine, tenant, USER, text)
        job.source_evidence_cids = [base, other]
        assert worker._fact_unit_signals_for_job(job)["independent_corroboration_count"] < 2, text
    paraphrase = seed_evidence(engine, tenant, USER, "Orion is hosted by Atlas.")
    job.source_evidence_cids = [base, paraphrase]
    assert worker._fact_unit_signals_for_job(job)["independent_corroboration_count"] == 2
    # Same IDs, different claim. A cached confirmation cannot follow the direction change.
    job.candidate_subject, job.candidate_object = "Orion", "Atlas"
    assert worker._fact_unit_signals_for_job(job)["independent_corroboration_count"] == 0


def test_numbered_subjects_and_reversed_actions_cannot_admit_a_single_source(engine):
    tenant = f"flight-{uuid4()}"

    def report(text):
        return seed_evidence(engine, tenant, "alice", text)

    base = report("Flight 7 follows Flight 12.")
    report("Flight 70 follows Flight 12.")
    report("Flight 7 follows Flight 21.")
    report("Flight 12 follows Flight 7.")
    worker = ConsolidationWorker(engine, [])
    job = ConsolidationJob(tenant, "route", "Flight 7", "Flight 7", "follows", "Flight 12", [base])
    assert worker._fact_unit_signals_for_job(job)["independent_corroboration_count"] == 1
    other = report("Tower confirms Flight 7 follows Flight 12.")
    assert worker._corroboration_cids_for_job(job) == [base, other]
    assert worker._fact_unit_signals_for_job(job)["independent_corroboration_count"] == 2


def test_short_names_and_versioned_terms_can_confirm_only_the_exact_claim():
    for name, value, other in (("AI", "ML", "MLX"), ("UI", "C++", "C"), ("東京", "大阪", "大坂"),
                               ("É", "R", "R2"), ("V2", "V3.1", "V3.11"), ("A/B", "C#", "C++"),
                               ("Dr. A. Lee", "M. K.", "M. I."), ("M.L.", "IoT", "Io")):
        engine = LocalMemoryEngine()
        base = _evidence(engine, f"{name} uses {value}.")
        _evidence(engine, f"Earlier, {name} uses {other}.")
        _evidence(engine, f"{value} uses {name}.")
        _evidence(engine, f"{name} uses {value}?")
        job = ConsolidationJob(TENANT, "claim", name, name, "uses", value, [base])
        worker = ConsolidationWorker(engine, [])
        assert worker._corroboration_cids_for_job(job) == [base]
        valid = _evidence(engine, f"Confirmed, {name} uses {value}.")
        assert worker._corroboration_cids_for_job(job) == [base, valid], name


def test_private_and_expired_captures_cannot_confirm_a_fact(engine, monkeypatch):
    from datetime import UTC, datetime, timedelta

    tenant = f"scope-{uuid4()}"
    now = datetime(2035, 1, 1, tzinfo=UTC)
    until = (now + timedelta(days=1)).isoformat()

    def report(label, user="alice", **fields):
        return seed_evidence(engine, tenant, user, f"{label} confirms Orion runs on AWS.",
                             source_identity=label, **fields)

    source = report("source")
    foreign = report("foreign", user="bob")
    hidden = report("hidden", access_policy={"allow_principals": ["bob"]})
    expired = report("expired", metadata={"expires_at": "2001-01-01"})
    malformed = report("bad", metadata={"expires_at": "invalid"})
    transient = report("transient", metadata={"valid_until": until})
    job = ConsolidationJob(tenant, "host", "Orion", "Orion", "runs_on", "AWS", [source])
    worker = ConsolidationWorker(engine, [], clock=lambda: now)
    for indexed in (True, False):
        if not indexed:
            monkeypatch.setattr(worker, "_local_corroboration_index", lambda *_: None)
        now = datetime(2035, 1, 1, tzinfo=UTC)
        job.source_evidence_cids = [source]
        job.user_id = None  # The older job format infers its owner from the source.
        assert worker._corroboration_cids_for_job(job) == [source, transient]
        assert worker._fact_unit_signals_for_job(job)["independent_corroboration_count"] == 2
        job.user_id = "alice"
        now += timedelta(days=1)
        assert worker._corroboration_cids_for_job(job) == [source]
        # Explicitly listing a second CID must not bypass the same owner or time checks.
        for cid in (foreign, hidden, expired, malformed, transient):
            job.source_evidence_cids = [source, cid]
            assert worker._fact_unit_signals_for_job(job)["independent_corroboration_count"] < 2
        job.source_evidence_cids = [source]
        assert worker.run_job(job).promoted is False


def test_repeat_reports_from_one_origin_keep_the_same_weight_in_both_orders(engine):
    tenant = f"repeat-{uuid4()}"
    cids = [
        seed_evidence(engine, tenant, USER, f"Note {n}: preferred database is Postgres.",
                      source_identity="same-note", trust_tier=n)
        for n in (0, 3)
    ]
    worker = ConsolidationWorker(engine, [])
    job = _job(cids)
    job.tenant_id = tenant
    forward = worker._fact_unit_signals_for_job(job)
    job.source_evidence_cids.reverse()
    backward = worker._fact_unit_signals_for_job(job)
    assert forward["independent_corroboration_count"] == forward["rejected_corroboration_count"] == 1
    assert forward == backward


def test_private_confirmation_cannot_promote_a_public_fact():
    engine = LocalMemoryEngine()
    source = _evidence(engine, "The preferred database is Postgres.")
    other = seed_evidence(engine, TENANT, "someone-else", "Their preferred database is Postgres.")
    worker = ConsolidationWorker(engine, [_case()])
    job = _job([source])
    job.user_id = USER
    result = worker.run_job(job)
    assert not result.promoted
    assert any("fact_external_corroboration" in reason for reason in result.failed_cases)
    job.source_evidence_cids.append(other)
    assert not worker.run_job(job).promoted
    job.source_evidence_cids.pop()
    _evidence(engine, "Independent note: preferred database remains Postgres.", source_type="note")
    assert worker.run_job(job).promoted


def test_a_copy_with_parent_citations_cannot_confirm_the_original(engine):
    from mnemosyne.models import Hit
    from mnemosyne.observations import Observation

    tenant = f"copy-{uuid4()}"
    text = "The preferred database is Postgres."
    original = seed_evidence(engine, tenant, USER, text)
    copies = [
        seed_evidence(engine, tenant, USER, f"Copy {i}: {text}", metadata=meta)
        for i, meta in enumerate([{"source_evidence_cid": original}, {"source_evidence_cids": [original]},
                                  {"provider_proposal": {"input_cids": [original]}}])
    ]
    worker = ConsolidationWorker(engine, [])
    job = _job([original])
    job.tenant_id = tenant
    assert worker._corroboration_cids_for_job(job) == [original]
    job.source_evidence_cids.extend(copies)
    assert worker._fact_unit_signals_for_job(job)["independent_corroboration_count"] == 1
    hit = Hit("fact", "assertion", tenant, "main", text, 1.0, "lexical", provenance=job.source_evidence_cids)
    _, report = next(engine._standing_sources([hit]))
    assert [r["cid"] for r in report["accepted_corroborators"]] == [original]
    obs = Observation(tenant, USER, "database", "preference", text, source_evidence_cids=job.source_evidence_cids)
    oid = engine.observation_upsert(obs)
    assert engine.observation_get(tenant, oid).independent_source_count == 1


def test_copy_cannot_open_a_second_vote_for_promotion():
    engine = LocalMemoryEngine()
    original = _evidence(engine, "The preferred database is Postgres.")
    seed_evidence(engine, TENANT, USER, "Copy: preferred database is Postgres.",
                  metadata={"source_evidence_cids": [original]})
    assert not ConsolidationWorker(engine, [_case()]).run_job(_job([original])).promoted


def test_supplied_copy_checks_every_parent_without_extra_reads(engine, monkeypatch):
    tenant = f"lineage-{uuid4()}"
    notes = [seed_evidence(engine, tenant, USER, prefix + "preferred database is Postgres.")
             for prefix in ("The ", "Confirmed, ")]
    foreign = seed_evidence(engine, tenant, "bob", "Bob's preferred database is Postgres.")

    def copy(name, parents):
        return seed_evidence(engine, tenant, USER, f"{name}: preferred database is Postgres.",
                             metadata={"source_evidence_cids": parents})

    ok = copy("Combined", notes)
    denied = [copy("Nested", [copy("Mixed", [notes[0], foreign])]), copy("Missing", ["a" * 64])]
    denied.append(seed_evidence(engine, tenant, USER, "Data only: preferred database is Postgres.",
                                capability_tags=["data-only"]))
    worker = ConsolidationWorker(engine, [])
    job = _job(notes + [ok])
    job.tenant_id = tenant
    monkeypatch.setattr(engine, "get_evidence", lambda *a, **kw: pytest.fail("unbatched read"))
    assert worker._corroboration_cids_for_job(job) == notes
    for cid in denied:
        job.source_evidence_cids = notes + [cid]
        assert not worker._corroboration_cids_for_job(job)


def test_queue_rechecks_scope_and_time_before_exposing_sources(engine):
    from datetime import UTC, datetime, timedelta

    now = datetime(2035, 1, 1, tzinfo=UTC)
    tenant = f"replay-{uuid4()}"
    seen = []

    class Recorder:
        def extract(self, tenant_id, payload, evidence):
            seen.append(("extract", [row.cid for row in evidence]))
            return {"candidates": [], "details": {}}

        def summarize(self, tenant_id, evidence):
            seen.append(("summarize", [row.cid for row in evidence]))
            return None

    recorder = Recorder()
    worker = ConsolidationWorker(engine, [], clock=lambda: now, consolidation_min_steps=0,
                                 candidate_extractor=recorder, summarizer=recorder)

    def enqueue(label, user=USER, **fields):
        cid = seed_evidence(engine, tenant, user, label, **fields)
        return {"tenant_id": tenant, "user_id": USER, "source_evidence_cids": [cid],
                "passes": ["extractor", "summarizer"], "now": now.isoformat()}

    deadline = (now + timedelta(seconds=1)).isoformat()
    temporary = enqueue("For this meeting only", metadata={"expires_at": deadline})
    cid, = temporary["source_evidence_cids"]
    worker.run_queue_payload(temporary)
    assert seen == [("extract", [cid]), ("summarize", [cid])]
    seen.clear()

    # A waiting job can outlive a source. Its saved timestamp is not a grant.
    now += timedelta(seconds=1)
    derived = enqueue("This digest depends on the meeting", metadata={"source_evidence_cids": [cid]})
    for job in (
        derived, temporary, enqueue("imported", metadata={"valid_until": deadline}),
        enqueue("malformed", metadata={"expires_at": "not a date"}),
        enqueue("expired", access_policy={"expires_at": deadline}),
        enqueue("restricted", access_policy={"allow_principals": ["other"]}),
        enqueue("another owner", user="other"),
    ):
        result = worker.run_queue_payload(job)
        assert seen == [], job["source_evidence_cids"]
        assert result.evidence_seen == 0
        assert "source_evidence_unavailable" in result.skipped


def test_replay_batches_keep_full_sources_in_order_and_recheck_erasure(engine, monkeypatch):
    from datetime import UTC, datetime
    from mnemosyne.consolidation import _SourceCustody

    tenant = f"batch-{uuid4()}"
    cids = [seed_evidence(
        engine, tenant, USER, f"Workshop note {i}", source_identity=f"turn-{i}",
        embedding=[0.0] * 1023 + [1.0],
        metadata={"day": i, "names": ["Mira", str(i)]}, access_policy={"allow_principals": [USER]},
    ) for i in range(12)]
    worker = ConsolidationWorker(engine, [])
    reader = engine.get_evidence
    expected = [reader(tenant, cid).to_dict() for cid in reversed(cids)]
    now = datetime.now(UTC)
    custody = _SourceCustody(engine)

    def select():
        return worker._select_sleep_cids(tenant, "main", cids, now=now, user_id=USER)

    with trace_sql(engine, tenant) as load:
        rows, missing, _ = worker._load_evidence(tenant, cids[::-1], "main", USER)
    assert rows[0].embedding == [0.0] * 1023 + [1.0]
    with trace_sql(engine, tenant) as statements:
        snapshot = custody.capture(tenant, "main", rows)
        assert snapshot and custody.unchanged(tenant, "main", snapshot, rows)
        assert select() == (cids, {}, None)
    assert not missing and [row.to_dict() for row in rows] == expected
    # Four reads of the documents, plus up to three policy queries in PostgreSQL.
    assert len(sql_reads(load + statements, "evidence")) <= 7
    for query in sql_reads(statements, "evidence"):
        fields = query.partition(" from ")[0].replace("null as embedding", "")
        assert "*" not in fields and "embedding" not in fields

    # Duplicate lookups remain detached. A caller can edit its copy inside
    # a transaction without affecting a later read or the stored record.
    with engine.source_transaction(tenant):
        engine.update_evidence_metadata(tenant, cids[0], {"day": 21})
        rows, missing, _ = worker._load_evidence(tenant, [cids[0], cids[1], cids[0]], "main", USER)
        assert not missing and [row.metadata["day"] for row in rows] == [21, 1, 21]
        rows[0].metadata["names"].clear()
        assert rows[-1].metadata["names"] == ["Mira", "0"]
    assert reader(tenant, cids[0]).metadata["names"] == ["Mira", "0"]
    engine.forget(tenant, cids[0])
    assert not custody.unchanged(tenant, "main", snapshot, rows)
    assert select() == (cids[1:], {cids[0]: "erased"}, None)

    with monkeypatch.context() as patch:
        patch.setattr(engine, "evidence_is_erased", lambda t, cid, b: cid == cids[2])
        assert select()[0] == [cids[1], *cids[3:]]

    # A host can put its own access controls on the single-record reader.
    monkeypatch.setattr(engine, "get_evidence", lambda t, cid, b: None if cid == cids[1] else reader(t, cid, b))
    assert select()[0] == cids[2:]
    rows, missing, _ = worker._load_evidence(tenant, cids, "main", USER)
    assert missing == cids[:2] and [row.cid for row in rows] == cids[2:]
