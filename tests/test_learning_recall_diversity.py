"""Repeated captured requests must not crowd useful evidence out of recall."""

from uuid import uuid4

import pytest

from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.models import Assertion, Evidence, parse_dt
from mnemosyne.policy import OperatingPolicy


@pytest.mark.parametrize("mixed", [False, True], ids=["sources", "mixed-memory"])
def test_repeated_requests_leave_room_for_the_answer(engine, mixed):
    tenant = f"turns-{uuid4()}"
    engine.policy.top_k = 3
    runtime = LearningRuntime(engine)
    query = "Where is the project release checklist stored?"
    answer = engine.append_evidence(Evidence(
        tenant_id=tenant, user_id="u", actor="user", source_type="note",
        content="The project release checklist is stored in docs/release/checklist.md.",
        trust_tier=0, access_policy={"tenant": tenant},
    ))
    if mixed:
        engine.upsert_assertion(Assertion(
            tenant_id=tenant, user_id="u", subject="project release", predicate="has",
            object="a checklist", source_evidence_cids=[answer], confidence=0.9,
            trust_tier=0, access_policy={"tenant": tenant},
        ))
    requests = []
    for i in range(40):
        observed = runtime.observe_turn(tenant, "u", f"chat-{i}", query, "")
        episode = runtime.writer.read(tenant)["episodes"][observed["episode_id"]]
        requests.extend(episode["source_cids"])

    result = engine.retrieve(query, tenant_id=tenant, record_access=False,
                             filt={"user_id": "u", "principal": "u"})

    assert answer in {hit.id for hit in result.hits}
    assert sum(hit.text == query for hit in result.hits) == 1
    # Diversity is a read-time choice, not erasure or merged source custody.
    assert len(set(requests)) == 40
    assert all(engine.get_evidence(tenant, cid).content == query for cid in requests)
    question = next(hit for hit in result.hits if hit.text == query)
    assert question.id in requests
    assert question.provenance == [question.id]
    other_user = engine.retrieve(query, tenant_id=tenant, record_access=False,
                                 filt={"user_id": "other", "principal": "other"})
    assert not set(requests) & {hit.id for hit in other_user.hits}


@pytest.mark.parametrize("source_type,history", [
    ("learning_turn", "ordered"), ("learning_turn", "deep"),
    ("learning_turn", "as_of"), ("event", "ordinary"),
    ("learning_turn", "image"), ("learning_turn", "different-pointers"),
])
def test_repeated_events_keep_their_history_and_non_transcript_identity(engine, source_type, history):
    tenant = f"history-{uuid4()}"
    cids = [engine.append_evidence(Evidence(
        tenant_id=tenant, user_id="u", actor="user", source_type=source_type,
        content="I checked the project release checklist.",
        modality="image" if history == "image" else "text",
        content_pointer=f"attachment-{day}" if history == "different-pointers" else None,
        document_segment_id=f"event-{day}", created_at=parse_dt(f"2026-11-0{day}T12:00:00Z"),
        trust_tier=0, access_policy={"tenant": tenant},
    )) for day in range(1, 4)]
    query = (
        "Show the project release checklist history earliest to latest"
        if history == "ordered" else "project release checklist"
    )
    filt = {
        "user_id": "u", "principal": "u", "evaluated_at": "2026-11-09T12:00:00Z",
    }
    if history == "as_of":
        filt["as_of"] = "2026-11-09T12:00:00Z"
    result = engine.retrieve(query, tenant_id=tenant, record_access=False,
                             deep=history == "deep", filt=filt)
    assert {hit.id for hit in result.hits} == set(cids)
    if history == "ordered":
        assert [hit.id for hit in result.hits] == cids


@pytest.fixture
def engine_policy():
    return OperatingPolicy(top_k=5, rerank_width=8)


def test_identical_shared_turns_preserve_distinct_authors(engine):
    tenant = f"shared-{uuid4()}"
    engine.policy.max_sensitivity = 2
    owners = {}
    for owner in ("alice", "bob"):
        cid = engine.append_evidence(Evidence(
            tenant, owner, "user", "learning_turn", "The project release checklist is ready.",
            sensitivity=2, access_policy={"tenant": tenant},
        ))
        owners[cid] = owner
    result = engine.retrieve("project release checklist", tenant, record_access=False,
                             filt={"max_sensitivity": 2, "role": "agent"})
    assert sorted(owners[hit.id] for hit in result.hits) == ["alice", "bob"]


def test_turn_diversity_reads_scopes_in_bulk(engine, monkeypatch):
    tenant = f"diverse-{uuid4()}"
    engine.policy.rerank_width = 32
    cids = {
        engine.append_evidence(Evidence(
            tenant, "alice", "user", "learning_turn", f"Project checklist {index % 4} ready for release.",
            document_segment_id=f"session-{index}", access_policy={"tenant": tenant},
        ))
        for index in range(16)
    }
    assert len(cids) == 16

    # A single page must require a single lookup, independent of distinct texts.
    monkeypatch.setenv("MNEMOSYNE_PARALLEL_CHANNELS", "0")
    batches = []
    bulk = engine.evidence_turn_scopes

    def tracked_batch(tenant_id, ids, branch):
        batches.append(set(ids))
        return bulk(tenant_id, ids, branch)

    monkeypatch.setattr(engine, "evidence_turn_scopes", tracked_batch)
    reads = []
    for name in ("get_evidence", "evidence_turn_scope"):
        if single := getattr(engine, name, None):
            def traced(*args, read=single, **kwargs):
                reads.append(args[1])
                return read(*args, **kwargs)

            monkeypatch.setattr(engine, name, traced)
    result = engine.retrieve("project release checklist", tenant, record_access=False,
                             filt={"user_id": "alice", "principal": "alice"})
    assert len(result.hits) == len({hit.text for hit in result.hits}) == 4
    assert all(hit.id in cids and hit.provenance == [hit.id] for hit in result.hits)
    assert len(reads) < len(cids)
    assert batches == [cids]


@pytest.mark.parametrize("scope", [
    {"user_id": "different", "principal": "different"}, {"working_user_id": "different"},
    {"working_session_id": "elsewhere"}, {"tenant_id": "other"}, {"principal": "different"},
])
def test_prepare_context_rejects_a_conflicting_identity_before_reading_memory(scope):
    from mnemosyne.engine import LocalMemoryEngine
    with LocalMemoryEngine() as store:
        runtime = LearningRuntime(store)
        with pytest.raises(ValueError, match="scope"):
            runtime.prepare_context("t", "u", "s", "where is the release?", read_scope=scope)
        assert not runtime.writer.store.history("t")


def test_context_preview_does_not_finalize_an_expired_episode(engine):
    tenant = f"preview-{uuid4()}"
    runtime = LearningRuntime(engine)
    engine.policy.learning_resolution_window_minutes = -1
    key = runtime.observe_turn(tenant, "u", "s", "Prepare the preview", "ok")["episode_id"]
    before = runtime.writer.store.history(tenant)
    assert runtime.episode(tenant, key)["status"] == "open"
    assert runtime.prepare_context(tenant, "u", "s", "check the build", record=False)["receipt_id"] is None
    assert runtime.episode(tenant, key)["status"] == "open"
    assert runtime.writer.store.history(tenant) == before
    runtime.prepare_context(tenant, "u", "s", "check the build")
    assert runtime.episode(tenant, key)["status"] != "open"


def test_learning_provenance_checks_one_batch_and_honors_independent_access(engine, monkeypatch):
    tenant = f"learning-{uuid4()}"
    runtime = LearningRuntime(engine)
    cids = [
        engine.append_evidence(Evidence(
            tenant, "u", "user", "chat", f"Release procedure {i}", trust_tier=1,
            access_policy={"tenant": tenant, "allow_principals": ["u" if i else "another"]},
        ))
        for i in range(24)
    ]
    reads = []
    load = engine._citation_rows

    def counted(owner, branch, ids, **kwargs):
        if "cur" not in kwargs:
            reads.append(set(ids))
        return load(owner, branch, ids, **kwargs)

    monkeypatch.setattr(engine, "_citation_rows", counted)
    assert runtime._sources_live(tenant, cids[1:], "u")
    assert not runtime._sources_live(tenant, cids, "u")
    assert reads == [set(cids[1:]), set(cids)]
    reads.clear()
    requests = [{"user_id": "u", "source_cids": [cid]} for cid in cids]
    other = {"user_id": "another", "source_cids": [cids[1]]}
    assert list(runtime._live_episodes(tenant, [other, *requests])) == requests[1:]
    assert reads == [set(cids)]
    reads.clear()
    events = [{"source": "tool", "name": "shell", "output": f"build outcome {i}"} for i in range(10)]
    key = runtime.observe_turn(tenant, "u", "s", "Run all checks", "Finished", tool_events=events)["episode_id"]
    episode = runtime.episode(tenant, key)
    assert len(episode["source_cids"]) == 12
    assert reads == [set(episode["source_cids"])]
