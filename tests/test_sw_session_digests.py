from __future__ import annotations

from mnemosyne.consolidation import DeterministicEvidenceSummarizer
from mnemosyne.models import Evidence


def _turn(content: str, cid: str) -> Evidence:
    return Evidence(tenant_id="t", user_id="u", actor="user", source_type="learning_turn", content=content, cid=cid)


def test_extractive_summarizer_keeps_central_sentences_verbatim_in_order():
    sources = [
        _turn("Hi there. The Apollo service runs on Postgres in the Lisbon region.", "c1"),
        _turn("Thanks!\nWe moved Apollo's Postgres replica to Lisbon last week.", "c2"),
        _turn("Apollo Postgres backups run nightly in Lisbon. Unrelated: I like tea.", "c3"),
    ]

    result = DeterministicEvidenceSummarizer().summarize("t", sources)

    assert result is not None
    assert result["strategy"] == "deterministic_extractive_centrality"
    assert result["source_cids"] == ["c1", "c2", "c3"]
    summary = result["summary"]
    assert summary == (
        "The Apollo service runs on Postgres in the Lisbon region. "
        "We moved Apollo's Postgres replica to Lisbon last week. "
        "Apollo Postgres backups run nightly in Lisbon."
    )
    assert "Hi there." not in summary and "tea" not in summary


def test_extractive_summarizer_caps_an_overlong_sentence_to_a_verbatim_prefix():
    words = " ".join(f"w{i}" for i in range(100))
    result = DeterministicEvidenceSummarizer().summarize("t", [_turn(words + ".", "c1")])

    assert result is not None
    assert result["summary"] == " ".join(f"w{i}" for i in range(64))


# --- session digests on the sleep path -------------------------------------------------------

from datetime import UTC, datetime, timedelta  # noqa: E402

import pytest  # noqa: E402

TENANT = "t-digest"
USER = "jake"
T0 = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)
SESSION_TURNS = [
    "The Apollo service runs on Postgres 16 in the Lisbon region.",
    "Apollo nightly backups go to the Lisbon Postgres replica.",
    "Maria owns the Apollo deployment pipeline.",
    "The Apollo Postgres cluster has three nodes.",
    "We pinned the Apollo Postgres driver to version 3.1.",
    "Apollo latency alerts page Maria first.",
    "The Lisbon region hosts the Apollo staging stack too.",
    "Apollo schema migrations run every Tuesday.",
    "The Apollo Postgres pool size is forty connections.",
    "Maria wants Apollo moved to Postgres 17 next quarter.",
    "Apollo read traffic goes through the Lisbon replica.",
    "The Apollo team reviews Postgres slow queries on Fridays.",
]
MORE_TURNS = [
    "Apollo Postgres 17 testing starts in the Lisbon staging stack.",
    "Maria scheduled the Apollo upgrade window for March.",
    "Apollo will keep three Postgres nodes after the upgrade.",
    "The Apollo upgrade runbook lives in the ops wiki.",
    "Apollo rollback uses the Lisbon replica snapshot.",
    "Maria signs off every Apollo Postgres change.",
]


def _engine(backend, root):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.sqlite_engine import SqliteEngine

    root.mkdir(parents=True, exist_ok=True)
    return LocalMemoryEngine(root / "store.json") if backend == "local" else SqliteEngine(root / "db")


def _user_turn_cids(engine, session_id):
    return [
        row["cid"]
        for row in engine.export_tenant(TENANT)["evidence"]
        if row.get("source_type") == "learning_turn"
        and row.get("actor") == "user"
        and row.get("session_id") == session_id
        and not row.get("erased")
    ]


def _sleep(engine, cids, at):
    from mnemosyne.consolidation import ConsolidationWorker, build_sleep_payload

    payload = build_sleep_payload(
        tenant_id=TENANT,
        source_evidence_cids=cids,
        requested_tier="medium",
        enqueued_at=at,
        not_after=at + timedelta(hours=6),
        item_limit=16,
        pass_limit=8,
        runtime_limit_seconds=15.0,
    )
    payload["user_id"] = USER
    worker = ConsolidationWorker(engine, gate_cases=[], consolidation_min_steps=0, clock=lambda: at + timedelta(seconds=5))
    return worker.run_sleep_payload(payload)


def _digests(engine, *, active_only=True):
    from mnemosyne.retrieval import is_retired_summary_metadata

    rows = [
        row
        for row in engine.export_tenant(TENANT)["evidence"]
        if row.get("source_type") == "consolidation-summary"
        and (row.get("metadata") or {}).get("summary", {}).get("kind") == "session_digest"
    ]
    return [row for row in rows if not is_retired_summary_metadata(row["metadata"])] if active_only else rows


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_sleep_writes_one_cited_session_digest(tmp_path, backend):
    from mnemosyne.experience.runtime import LearningRuntime

    engine = _engine(backend, tmp_path / backend)
    try:
        runtime = LearningRuntime(engine)
        for text in SESSION_TURNS:
            runtime.observe_turn(TENANT, USER, "s1", text, "Noted.")
        for text in SESSION_TURNS[:2]:
            runtime.observe_turn(TENANT, USER, "s2", text.replace("Apollo", "Hermes"), "Noted.")
        s1 = _user_turn_cids(engine, "s1")
        s2 = _user_turn_cids(engine, "s2")
        assert len(s1) == 12 and len(s2) == 2

        result = _sleep(engine, s1 + s2, T0)

        digests = _digests(engine)
        assert len(digests) == 1, result.sleep_receipt
        assert result.sleep_receipt["session_digests"]["written"] == [digests[0]["cid"]]
        summary = digests[0]["metadata"]["summary"]
        assert summary["session_id"] == "s1"
        assert sorted(summary["source_evidence_cids"]) == sorted(s1)
        sources = [engine.get_evidence(TENANT, cid) for cid in s1]
        assert summary["time_range"] == {
            "start": min(item.created_at for item in sources).astimezone(UTC).isoformat(),
            "end": max(item.created_at for item in sources).astimezone(UTC).isoformat(),
        }
        text = digests[0]["content"].split("\n\n[gist ")[0]
        sentences = [part for part in text.split(". ") if part]
        assert sentences
        for sentence in sentences:
            assert any(sentence.rstrip(".") in item.content for item in sources), sentence
    finally:
        engine.close()


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_growing_session_keeps_one_active_digest_over_all_turns(tmp_path, backend):
    from mnemosyne.experience.runtime import LearningRuntime

    engine = _engine(backend, tmp_path / backend)
    try:
        runtime = LearningRuntime(engine)
        for text in SESSION_TURNS:
            runtime.observe_turn(TENANT, USER, "s1", text, "Noted.")
        first_cids = _user_turn_cids(engine, "s1")
        _sleep(engine, first_cids, T0)
        [first] = _digests(engine)

        for text in MORE_TURNS:
            runtime.observe_turn(TENANT, USER, "s1", text, "Noted.")
        new_cids = [cid for cid in _user_turn_cids(engine, "s1") if cid not in first_cids]
        assert len(new_cids) == 6
        result = _sleep(engine, new_cids, T0 + timedelta(hours=1))

        [second] = _digests(engine)
        assert second["cid"] != first["cid"]
        assert sorted(second["metadata"]["summary"]["source_evidence_cids"]) == sorted(first_cids + new_cids)
        assert result.sleep_receipt["session_digests"]["retired"] == [first["cid"]]
        retired = next(row for row in _digests(engine, active_only=False) if row["cid"] == first["cid"])
        assert retired["metadata"]["summary"]["superseded_by"] == second["cid"]

        again = _sleep(engine, new_cids, T0 + timedelta(hours=2))
        assert again.sleep_receipt["session_digests"]["written"] == []
        assert again.sleep_receipt["session_digests"]["unchanged"] == 1
    finally:
        engine.close()


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_default_recall_prefers_turns_and_sensemaking_serves_the_digest(tmp_path, backend):
    from mnemosyne.experience.runtime import LearningRuntime

    engine = _engine(backend, tmp_path / backend)
    try:
        runtime = LearningRuntime(engine)
        for text in SESSION_TURNS:
            runtime.observe_turn(TENANT, USER, "s1", text, "Noted.")
        query = "What is the Apollo Postgres pool size?"
        sensemaking = {"query_mode": "global_sensemaking", "user_id": USER}

        def fact_ids():
            result = engine.retrieve(query, TENANT, filt={"user_id": USER}, record_access=False)
            return [(hit.kind, hit.id) for hit in result.hits]

        before = fact_ids()
        assert engine.retrieve("Apollo themes", TENANT, filt=sensemaking, record_access=False).hits == []

        _sleep(engine, _user_turn_cids(engine, "s1"), T0)
        [digest] = _digests(engine)

        assert fact_ids() == before
        themes = engine.retrieve("Apollo themes", TENANT, filt=sensemaking, record_access=False)
        assert [hit.id for hit in themes.hits] == [digest["cid"]]
    finally:
        engine.close()


def _supersede_source(engine, cid):
    from mnemosyne.models import Assertion

    live = [
        row for row in engine.export_tenant(TENANT)["assertions"]
        if cid in row.get("source_evidence_cids", []) and row.get("status") != "superseded"
    ]
    assert not live  # the turn has no other live support, so the sleep gate now refuses it
    engine.upsert_assertion(
        Assertion(tenant_id=TENANT, user_id=USER, subject="apollo", predicate="note", object=cid[:8],
                  source_evidence_cids=[cid], status="superseded")
    )


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_stale_or_erased_sources_rederive_or_retire_the_digest(tmp_path, backend):
    from mnemosyne.experience.runtime import LearningRuntime

    engine = _engine(backend, tmp_path / backend)
    try:
        runtime = LearningRuntime(engine)
        for text in SESSION_TURNS:
            runtime.observe_turn(TENANT, USER, "s1", text, "Noted.")
        for text in MORE_TURNS[:3]:
            runtime.observe_turn(TENANT, USER, "s2", text.replace("Apollo", "Hermes"), "Noted.")
        s1, s2 = _user_turn_cids(engine, "s1"), _user_turn_cids(engine, "s2")
        _sleep(engine, s1 + s2, T0)
        by_session = {row["metadata"]["summary"]["session_id"]: row for row in _digests(engine)}
        assert set(by_session) == {"s1", "s2"}
        cited = by_session["s1"]["metadata"]["summary"]["source_evidence_cids"]

        # s1 gets no new turn; its superseded turn still leaves the digest stale. s2 drops below three.
        stale_s1 = next(cid for cid in cited if cid != s1[-1])
        _supersede_source(engine, stale_s1)
        _supersede_source(engine, s2[0])
        result = _sleep(engine, [s1[-1]], T0 + timedelta(hours=1))
        report = result.sleep_receipt["session_digests"]
        [s1_digest] = _digests(engine)
        assert s1_digest["metadata"]["summary"]["session_id"] == "s1"
        assert sorted(s1_digest["metadata"]["summary"]["source_evidence_cids"]) == sorted(set(s1) - {stale_s1})
        assert sorted(report["retired"]) == sorted([by_session["s1"]["cid"], by_session["s2"]["cid"]])

        # Erasure: the digest quoting a forgotten turn is erased with it, and the next sleep re-derives it.
        quoted = s1_digest["content"].split("\n\n[gist ")[0]
        forgotten = next(
            cid for cid in s1_digest["metadata"]["summary"]["source_evidence_cids"]
            if cid != s1[-1] and engine.get_evidence(TENANT, cid).content in quoted
        )
        engine.forget(TENANT, forgotten)
        assert engine.evidence_is_erased(TENANT, s1_digest["cid"])
        for filt in ({"user_id": USER}, {"user_id": USER, "query_mode": "global_sensemaking"}):
            hits = engine.retrieve("Apollo Postgres Lisbon Maria", TENANT, filt=filt, record_access=False).hits
            assert s1_digest["cid"] not in {hit.id for hit in hits}
        _sleep(engine, [s1[-1]], T0 + timedelta(hours=2))
        [rederived] = _digests(engine)
        assert forgotten not in rederived["metadata"]["summary"]["source_evidence_cids"]
        assert len(rederived["metadata"]["summary"]["source_evidence_cids"]) == len(s1) - 2
    finally:
        engine.close()


def test_digest_step_stops_at_the_sleep_deadline(tmp_path):
    from mnemosyne.consolidation import ConsolidationWorker
    from mnemosyne.experience.runtime import LearningRuntime

    engine = _engine("local", tmp_path)
    try:
        runtime = LearningRuntime(engine)
        for text in SESSION_TURNS[:4]:
            runtime.observe_turn(TENANT, USER, "s1", text, "Noted.")
        worker = ConsolidationWorker(engine, gate_cases=[], clock=lambda: T0)
        report = worker._refresh_session_digests(
            TENANT, "main", _user_turn_cids(engine, "s1"), {}, now=T0, user_id=USER, deadline=T0
        )
        assert report["skipped"] == "runtime_limit" and report["written"] == []
        assert _digests(engine) == []
    finally:
        engine.close()


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_session_back_at_an_earlier_turn_set_reactivates_that_digest(tmp_path, backend):
    from mnemosyne.experience.runtime import LearningRuntime

    engine = _engine(backend, tmp_path / backend)
    try:
        runtime = LearningRuntime(engine)
        for text in SESSION_TURNS[:4]:
            runtime.observe_turn(TENANT, USER, "s1", text, "Noted.")
        first_cids = _user_turn_cids(engine, "s1")
        _sleep(engine, first_cids, T0)
        [first] = _digests(engine)
        runtime.observe_turn(TENANT, USER, "s1", SESSION_TURNS[4], "Noted.")
        [fifth] = [cid for cid in _user_turn_cids(engine, "s1") if cid not in first_cids]
        _sleep(engine, [fifth], T0 + timedelta(hours=1))
        [grown] = _digests(engine)

        # The fifth turn's only fact is superseded from another session: s1 is back at its first four turns,
        # whose words and sources hash to the retired first digest.
        runtime.observe_turn(TENANT, USER, "s2", MORE_TURNS[0], "Noted.")
        _supersede_source(engine, fifth)
        _sleep(engine, _user_turn_cids(engine, "s2"), T0 + timedelta(hours=2))

        [current] = _digests(engine)
        assert current["cid"] == first["cid"]
        retired = next(row for row in _digests(engine, active_only=False) if row["cid"] == grown["cid"])
        assert retired["metadata"]["summary"]["superseded_by"] == first["cid"]
    finally:
        engine.close()


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_gist_over_the_same_turns_does_not_retire_the_session_digest(tmp_path, backend):
    from mnemosyne.consolidation import ConsolidationWorker, build_sleep_payload
    from mnemosyne.experience.runtime import LearningRuntime

    engine = _engine(backend, tmp_path / backend)
    try:
        runtime = LearningRuntime(engine)
        for text in SESSION_TURNS[:4]:
            runtime.observe_turn(TENANT, USER, "s1", text, "Noted.")
        cids = _user_turn_cids(engine, "s1")
        for hour in range(2):
            at = T0 + timedelta(hours=hour)
            # The fast tier runs the summarizer pass over exactly the session's turns.
            payload = build_sleep_payload(
                tenant_id=TENANT, source_evidence_cids=cids, requested_tier="fast", enqueued_at=at,
                not_after=at + timedelta(hours=6), item_limit=16, pass_limit=8, runtime_limit_seconds=15.0,
            )
            payload["user_id"] = USER
            worker = ConsolidationWorker(
                engine, gate_cases=[], consolidation_min_steps=0, clock=lambda at=at: at + timedelta(seconds=5)
            )
            worker.run_sleep_payload(payload)
            [digest] = _digests(engine)
            assert digest["metadata"]["summary"]["session_id"] == "s1"
    finally:
        engine.close()
