"""Lane B2 byte-parity tests for the local/SQLite engine perf work.

Covers four pure-speed changes:

* the LocalMemoryEngine candidate-scan memo (``_candidate_hits`` LRU + clone
  hand-out; kill-switch ``MNEMOSYNE_CANDIDATE_MEMO=0``);
* the SqliteEngine scan-oracle memo (``_scan_oracle`` hydration shared across
  the dense/lexical channels of one retrieve; same kill-switch);
* the ``rrf_fuse`` local-branch reconstruction that replaced
  ``copy.deepcopy`` (proven against a deepcopy reference kept here);
* the graph-PPR node->relation pair index (edge to a seed preferred);
* the capability-default ``MNEMOSYNE_PARALLEL_CHANNELS`` channel overlap;
* the default-OFF ``MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE`` LRU, which stores
  only post-sanitization results and invalidates on engine mutation tokens.

Each test proves the optimized path produces results deep-equal to the
previous/pure path — order, scores, and metadata included.
"""

from __future__ import annotations

import copy
import shutil
from contextlib import closing
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mnemosyne import pipeline as pipeline_mod
from mnemosyne.algorithms import rrf_fuse
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence, Hit, Preference, Relation
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import sample_hit, seed_assertion, seed_evidence, seed_relation

TENANT = "tenant-perf-b2"
USER = "user-perf-b2"
QUERY = "the delivery deadline for project helios"
FROZEN_NOW = datetime(2026, 7, 5, 12, 0, 0, tzinfo=UTC)


def _freeze_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin retrieve-time clocks so paired engines compute identical recency/
    read-mark values regardless of wall-clock spacing between the runs."""
    for target in (
        "mnemosyne.models.utc_now",
        "mnemosyne.engine.utc_now",
        "mnemosyne._engine_common.utc_now",
        "mnemosyne.retrieval.utc_now",
        "mnemosyne.sqlite_engine.utc_now",
        # The retrieval pipeline reads the request instant once and hands it to activation.
        "mnemosyne.pipeline.utc_now",
    ):
        monkeypatch.setattr(target, lambda: FROZEN_NOW)


def _seed(engine: LocalMemoryEngine | SqliteEngine) -> dict[str, object]:
    cids = [
        seed_evidence(
            engine, TENANT, USER, content,
            source_type="seed", trust_tier=0, access_policy={"tenant": TENANT},
        )
        for content in (
            "Project Helios has a delivery deadline of Q3 2026.",
            "Mara is assigned to project Helios.",
            "Project Aurora is budgeted at 90k for the year.",
        )
    ]
    assertion_id = seed_assertion(
        engine, TENANT, "project helios", "has deadline", "Q3 2026",
        user_id=USER, source_evidence_cids=[cids[0]], confidence=0.9, trust_tier=0,
        access_policy={"tenant": TENANT},
    )
    preference_id = engine.add_preference(
        Preference(
            tenant_id=TENANT,
            user_id=USER,
            category="workflow",
            statement="Track every project delivery deadline in the release plan.",
            explicit=True,
            source_evidence_cids=[cids[0]],
            access_policy={"tenant": TENANT},
        )
    )
    relation_id = seed_relation(
        engine, TENANT, "helios", "has_deadline", "q3 2026",
        source_evidence_cids=[cids[0]], access_policy={"tenant": TENANT},
    )
    return {
        "cids": cids,
        "assertion_id": assertion_id,
        "preference_id": preference_id,
        "relation_id": relation_id,
    }


def _retrieve_sequence(engine: LocalMemoryEngine | SqliteEngine) -> list[dict]:
    """Shallow, shallow-again (post read-marks), then deep — the staleness-
    sensitive sequence: read-marks mutate access counts between calls."""
    return [
        engine.retrieve(QUERY, TENANT).to_dict(),
        engine.retrieve(QUERY, TENANT).to_dict(),
        engine.retrieve(QUERY, TENANT, deep=True).to_dict(),
    ]


# --------------------------------------------------------------------------- #
# Task 1 — LocalMemoryEngine candidate-scan memo
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("read_only", [True, False])
def test_local_candidate_memo_byte_identical_and_single_scan_per_retrieve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read_only: bool
) -> None:
    _freeze_time(monkeypatch)
    store = tmp_path / "store.json"
    with closing(LocalMemoryEngine(store_path=store)) as seed:
        _seed(seed)

    # Both engines start with exactly the same source rows. Writable reads update
    # lifecycle counters that the next read must see, without rescanning the ledger.
    plain = LocalMemoryEngine(store_path=store, read_only=read_only)
    memo = LocalMemoryEngine(store_path=shutil.copyfile(store, tmp_path / "memo.json"), read_only=read_only)

    scans = 0
    real_scan = LocalMemoryEngine._candidate_hits_uncached

    def counting_scan(self: LocalMemoryEngine, filt: dict) -> list[Hit]:
        nonlocal scans
        scans += 1
        return real_scan(self, filt)

    monkeypatch.setattr(LocalMemoryEngine, "_candidate_hits_uncached", counting_scan)

    with closing(plain), closing(memo):
        monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "0")
        plain_results = _retrieve_sequence(plain)

        monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
        scans = 0
        first = memo.retrieve(QUERY, TENANT)
        # The core claim: vector + lexical shared ONE candidate scan.
        assert scans == 1
        memo_results = [
            first.to_dict(),
            memo.retrieve(QUERY, TENANT).to_dict(),
            memo.retrieve(QUERY, TENANT, deep=True).to_dict(),
        ]

    assert memo_results == plain_results
    assert scans == 1
    if not read_only:
        assert any(h["metadata"].get("lifecycle", {}).get("access_count", 0) > 0 for h in memo_results[1]["hits"])


@pytest.mark.parametrize("channel", ["lexical_search", "vector_search", "semantic", "segments"])
def test_local_top_k_clones_only_winners_and_preserves_ties(channel, monkeypatch):
    import mnemosyne.engine as local
    from mnemosyne.retrieval import RetrievalAdapters

    class Tied:
        def embed(self, text):
            return [1., 0.]

    with closing(LocalMemoryEngine()) as engine:
        if channel in {"semantic", "segments"}:
            engine.adapters = RetrievalAdapters(embedding=Tied(), embed_missing_on_read=channel == "semantic")
        ordered = [engine.append_evidence(Evidence(
            TENANT, USER, "user", "document", QUERY, document_segment_id=f"part-{i}",
            embedding=[0.6, 0.8] if channel == "segments" else None,
        )) for i in range(60)]
        if channel == "segments":
            for cid in ordered[:4]:
                assert engine.set_evidence_segment_vectors(TENANT, cid, [(0, 3, [1., 0.])])
        search = engine.lexical_search if channel == "lexical_search" else engine.vector_search
        filt = {"tenant_id": TENANT, "user_id": USER}
        full = search(QUERY, 60, filt)
        assert [hit.id for hit in full] == ordered
        if channel == "segments":
            assert full[0].score == full[0].metadata["dense_segment"]["score"] == 1.
            assert full[4].score == pytest.approx(0.6)
        cloned = []
        original = local._clone_candidate_hit
        monkeypatch.setattr(local, "_clone_candidate_hit", lambda hit: cloned.append(hit.id) or original(hit))
        assert search(QUERY, 0, filt) == []
        assert search(QUERY, 3, filt) == full[:3]
        assert cloned == ordered[:3]


@pytest.mark.parametrize("annotated", [False, True])
def test_local_read_and_write_detach_mutable_evidence_fields(annotated):
    class Score(float):
        pass

    vector = [0.5] * 128
    if annotated:
        vector[-1] = Score(0.5)
        vector[-1].labels = ["initial"]
    engine = LocalMemoryEngine()
    original = Evidence(
        TENANT, USER, "user", "chat", "Solstice delivery", created_at=FROZEN_NOW,
        metadata={"history": [{"versions": [1]}], "vector": vector}, access_policy={"allow_principals": [USER]},
        capability_tags=["manual"], signed_provenance={"chain": ["initial"]}, embedding=vector,
    )
    cid = engine.append_evidence(original)
    baseline = engine.get_evidence(TENANT, cid)
    assert baseline is not None and baseline.embedding == [0.5] * 128
    assert baseline.embedding is baseline.metadata["vector"]
    expected = copy.deepcopy(baseline)
    for row in (original, baseline):
        row.metadata["history"][0]["versions"].append(2)
        row.access_policy["allow_principals"].clear()
        row.signed_provenance["chain"].clear()
        row.capability_tags.clear()
        if annotated:
            row.embedding[-1].labels.clear()
            assert engine.get_evidence(TENANT, cid).embedding[-1].labels == ["initial"]
        row.embedding.clear()
        assert engine.get_evidence(TENANT, cid) == expected


def test_local_candidate_memo_clones_are_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = LocalMemoryEngine()
    _seed(engine)
    cid = seed_evidence(engine, TENANT, USER, "Helios release authorization",
                        metadata={"earned_autonomy": {"proof": (["signed"],)}})
    filt = {"tenant_id": TENANT, "branch": "main"}

    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "0")
    baseline = [hit.to_dict() for hit in engine._candidate_hits(filt)]

    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
    first = engine._candidate_hits(filt)
    assert [hit.to_dict() for hit in first] == baseline

    # Channel-style mutation on one caller's hits, including nested metadata.
    first[0].score = 123.0
    first[0].channel = "dense_hash"
    first[0].metadata["stored_embedding_used"] = True
    for value in first[0].metadata.values():
        if isinstance(value, dict):
            value["poisoned"] = True
    proof = next(h for h in first if h.id == cid).metadata["earned_autonomy"]["proof"]
    proof[0].clear()

    second = engine._candidate_hits(filt)
    assert [hit.to_dict() for hit in second] == baseline
    assert engine.get_evidence(TENANT, cid).metadata["earned_autonomy"]["proof"] == (["signed"],)
    assert all(a is not b for a, b in zip(first, second, strict=True))


def test_local_candidate_memo_invalidates_on_write(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = LocalMemoryEngine()
    _seed(engine)
    filt = {"tenant_id": TENANT, "branch": "main"}

    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
    before = engine._candidate_hits(filt)
    scanned = []
    project = engine._candidate_hits_uncached

    def measure(filt, **kwargs):
        batch = kwargs.get("evidence_items")
        scanned.append(None if batch is None else [ev.cid for ev in batch])
        return project(filt, **kwargs)

    monkeypatch.setattr(engine, "_candidate_hits_uncached", measure)
    seed_evidence(engine, "other", "elsewhere", "Classified launch date")
    new_cid = seed_evidence(
        engine, TENANT, USER, "A freshly appended deadline note about project Helios.",
        source_type="seed", trust_tier=0, access_policy={"tenant": TENANT},
    )
    after = engine._candidate_hits(filt)
    assert len(after) == len(before) + 1
    assert new_cid in {hit.id for hit in after}
    assert scanned == [[new_cid]]

    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "0")
    uncached = [hit.to_dict() for hit in engine._candidate_hits(filt)]
    assert [hit.to_dict() for hit in after] == uncached


# --------------------------------------------------------------------------- #
def test_incremental_reads_reevaluate_unresolved_sources_and_expiry(monkeypatch):
    from datetime import timedelta

    _freeze_time(monkeypatch)
    engine = LocalMemoryEngine()
    filt = {"tenant_id": TENANT}
    source = Evidence(TENANT, USER, "user", "chat", "Helios schedule", metadata={
        "expires_at": (FROZEN_NOW + timedelta(minutes=1)).isoformat(),
    })
    fact = seed_assertion(engine, TENANT, "Helios", "starts", "Tuesday",
                          source_evidence_cids=[source.computed_cid()], trust_tier=0)
    assert not engine._candidate_hits(filt)
    cid = engine.append_evidence(source)
    assert [h.id for h in engine._candidate_hits(filt)] == [cid, fact]
    normal = seed_evidence(engine, TENANT, USER, "Open launch checklist")
    assert [h.id for h in engine._candidate_hits(filt)] == [cid, normal, fact]
    for target in ("mnemosyne.engine.utc_now", "mnemosyne.retrieval.utc_now"):
        monkeypatch.setattr(target, lambda: FROZEN_NOW + timedelta(minutes=2))
    later = seed_evidence(engine, TENANT, USER, "Later checklist")
    assert [h.id for h in engine._candidate_hits(filt)] == [normal, later]


# Task 1 (SQLite) — scan-oracle memo
# --------------------------------------------------------------------------- #

def _seed_sqlite_root(root: Path) -> None:
    engine = SqliteEngine(root)
    _seed(engine)
    engine.close()


def test_sqlite_scan_memo_byte_identical_and_single_hydration_per_retrieve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze_time(monkeypatch)
    root_plain = tmp_path / "plain"
    _seed_sqlite_root(root_plain)
    root_memo = tmp_path / "memo"
    shutil.copytree(root_plain, root_memo)

    plain = SqliteEngine(root_plain)
    memo = SqliteEngine(root_memo)
    try:
        hydrations = 0
        real_hydrate = SqliteEngine._hydrate_scan_oracle

        def counting_hydrate(self: SqliteEngine, filt: dict, **kwargs):
            nonlocal hydrations
            hydrations += 1
            return real_hydrate(self, filt, **kwargs)

        monkeypatch.setattr(SqliteEngine, "_hydrate_scan_oracle", counting_hydrate)

        monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "0")
        plain_results = _retrieve_sequence(plain)

        monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
        hydrations = 0
        first = memo.retrieve(QUERY, TENANT)
        # The core claim: dense + lexical shared ONE SQL hydration.
        assert hydrations == 1
        memo_results = [
            first.to_dict(),
            memo.retrieve(QUERY, TENANT).to_dict(),
            memo.retrieve(QUERY, TENANT, deep=True).to_dict(),
        ]

        assert memo_results == plain_results
    finally:
        plain.close()
        memo.close()


def test_sqlite_scan_memo_invalidates_on_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "root"
    _seed_sqlite_root(root)
    engine = SqliteEngine(root)
    try:
        monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
        filt = {"tenant_id": TENANT, "branch": "main"}
        oracle_before = engine._scan_oracle(filt)
        new_cid = seed_evidence(
            engine, TENANT, USER, "A freshly appended deadline note about project Helios.",
            source_type="seed", trust_tier=0, access_policy={"tenant": TENANT},
        )
        oracle_after = engine._scan_oracle(filt)
        assert oracle_after is not oracle_before
        assert len(oracle_after.evidence) == len(oracle_before.evidence) + 1
        assert any(ev.cid == new_cid for ev in oracle_after.evidence.values())
    finally:
        engine.close()


# --------------------------------------------------------------------------- #
# Task 2 — graph PPR node->relation pair index (seed edge first)
# --------------------------------------------------------------------------- #

def test_graph_ppr_pair_index_prefers_edge_to_seed() -> None:
    engine = LocalMemoryEngine()
    cid = seed_evidence(
        engine, TENANT, USER, "Graph seed evidence grounding the alpha beta gamma relations.",
        source_type="seed", trust_tier=0, access_policy={"tenant": TENANT},
    )

    def relation(source: str, target: str) -> str:
        return seed_relation(
            engine, TENANT, source, "linked_to", target,
            source_evidence_cids=[cid], access_policy={"tenant": TENANT},
        )

    r1 = relation("alpha", "beta")
    r2 = relation("beta", "gamma")
    r3 = relation("alpha", "gamma")

    hits = engine.graph_ppr(["alpha"], k=10, tenant_id=TENANT, branch="main")
    hit_ids = [hit.id for hit in hits if hit.kind == "relation"]

    # Each ranked neighbour yields its edge to the seed, not its oldest edge:
    # node "beta" -> (alpha, beta) -> r1; node "gamma" -> (alpha, gamma) -> r3.
    # r2 (beta, gamma) does not touch the seed and both nodes have a seed edge.
    assert set(hit_ids) == {r1, r3}
    assert r2 not in hit_ids
    assert {hit.id for hit in hits if hit.kind != "relation"} == {cid}
    assert all(hit.channel == "graph_ppr" for hit in hits if hit.kind == "relation")


# --------------------------------------------------------------------------- #
# Task 3 — rrf_fuse local branch: reconstruction equals the old deepcopy
# --------------------------------------------------------------------------- #

def _fuse_hit(hit_id: str, kind: str, channel: str, score: float) -> Hit:
    return Hit(
        id=hit_id,
        kind=kind,  # type: ignore[arg-type]
        tenant_id=TENANT,
        branch="main",
        text=f"text for {hit_id}",
        score=score,
        channel=channel,
        provenance=[f"cid-{hit_id}"],
        trust_tier=1,
        sensitivity=0,
        metadata={
            "confidence": 0.5,
            "privacy": {"redactions": ["r1"], "nested": {"depth": 2}},
            "lifecycle": {"access_count": 3},
        },
    )


def _rrf_fuse_deepcopy_reference(ranked_lists: list[list[Hit]], k: int, *, rrf_k: float) -> list[Hit]:
    """The pre-optimization local branch of rrf_fuse, verbatim (deepcopy)."""
    by_id: dict[tuple[str, str], Hit] = {}
    scores: dict[tuple[str, str], float] = defaultdict(float)
    channels: dict[tuple[str, str], list[str]] = defaultdict(list)
    for ranked in ranked_lists:
        for rank, hit in enumerate(ranked, start=1):
            key = (hit.kind, hit.id)
            by_id[key] = hit
            scores[key] += 1.0 / (rrf_k + rank)
            channels[key].append(hit.channel)
    fused = []
    for key, hit in by_id.items():
        item = copy.deepcopy(hit)
        item.score = scores[key]
        item.channel = "+".join(sorted(set(channels[key])))
        fused.append(item)
    return sorted(fused, key=lambda item: item.score, reverse=True)[:k]


def test_rrf_fuse_local_branch_matches_deepcopy_reference() -> None:
    dense = [
        _fuse_hit("e1", "evidence", "dense_hash", 0.9),
        _fuse_hit("a1", "assertion", "dense_hash", 0.7),
        _fuse_hit("e2", "evidence", "dense_hash", 0.5),
    ]
    lexical = [
        _fuse_hit("e2", "evidence", "lexical", 0.8),
        _fuse_hit("e1", "evidence", "lexical", 0.6),
        _fuse_hit("p1", "preference", "lexical", 0.3),
    ]
    graph = [_fuse_hit("r1", "relation", "graph_ppr", 0.4)]
    ranked_lists = [dense, lexical, graph]

    expected = _rrf_fuse_deepcopy_reference(
        [[copy.deepcopy(hit) for hit in ranked] for ranked in ranked_lists], 4, rrf_k=60.0
    )
    actual = rrf_fuse(ranked_lists, 4, rrf_k=60.0)

    assert actual == expected  # dataclass field-by-field equality
    assert [hit.to_dict() for hit in actual] == [hit.to_dict() for hit in expected]


# --------------------------------------------------------------------------- #
# Task 4 — MNEMOSYNE_PARALLEL_CHANNELS (capability default, byte-identical)
# --------------------------------------------------------------------------- #

def test_parallel_channels_uses_capability_default_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MNEMOSYNE_PARALLEL_CHANNELS", raising=False)
    monkeypatch.setattr(pipeline_mod, "_parallel_channels_default_enabled", lambda: True)
    assert pipeline_mod.parallel_channels_enabled() is True

    monkeypatch.setattr(pipeline_mod, "_parallel_channels_default_enabled", lambda: False)
    assert pipeline_mod.parallel_channels_enabled() is False


def test_parallel_channels_flag_overrides_capability_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pipeline_mod, "_parallel_channels_default_enabled", lambda: False)
    monkeypatch.setenv("MNEMOSYNE_PARALLEL_CHANNELS", "1")
    assert pipeline_mod.parallel_channels_enabled() is True

    monkeypatch.setattr(pipeline_mod, "_parallel_channels_default_enabled", lambda: True)
    monkeypatch.setenv("MNEMOSYNE_PARALLEL_CHANNELS", "0")
    assert pipeline_mod.parallel_channels_enabled() is False


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_parallel_channels_match_serial_results(tmp_path, monkeypatch, backend):
    import threading

    _freeze_time(monkeypatch)
    monkeypatch.setenv("MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE", "0")
    root = tmp_path / "store"
    monkeypatch.setattr(pipeline_mod, "_parallel_channels_default_enabled", lambda: True)
    with closing(LocalMemoryEngine(store_path=root) if backend == "local" else SqliteEngine(root)) as seed:
        _seed(seed)
        for index in range(seed.policy.rerank_width):
            seed_evidence(seed, TENANT, USER, f"Interview notes from person {index}.")

    def run(parallel):
        if parallel is None:
            monkeypatch.delenv("MNEMOSYNE_PARALLEL_CHANNELS", raising=False)
        else:
            monkeypatch.setenv("MNEMOSYNE_PARALLEL_CHANNELS", "1" if parallel else "0")
        caller = threading.get_ident()
        calls = []
        engine = (LocalMemoryEngine(store_path=root, read_only=True) if backend == "local"
                  else SqliteEngine(shutil.copytree(root, tmp_path / str(parallel))))
        with closing(engine):
            graph = engine.graph_ppr

            def observe(*args, **kwargs):
                calls.append(threading.get_ident() != caller)
                return graph(*args, **kwargs)

            monkeypatch.setattr(engine, "graph_ppr", observe)
            results = _retrieve_sequence(engine)
            results.append(engine.retrieve("What did I say about Helios today?", TENANT).to_dict())
        assert calls == [bool(parallel)] * len(results)
        return results

    assert run(False) == run(True) == run(None)


def test_retrieval_releases_closed_ledger_without_waiting_for_cyclic_gc(monkeypatch):
    import sys
    import weakref

    if sys.implementation.name != "cpython":
        pytest.skip("immediate release depends on reference counting")
    monkeypatch.setenv("MNEMOSYNE_PARALLEL_CHANNELS", "0")
    with LocalMemoryEngine() as engine:
        seed_evidence(engine, TENANT, USER, "Helios delivery deadline is Monday.")
        assert engine.retrieve(QUERY, TENANT, record_access=False).hits
        owner = weakref.ref(engine)
    del engine
    assert owner() is None


def test_parallel_search_only_schedules_active_channels(monkeypatch):
    _freeze_time(monkeypatch)
    monkeypatch.setenv("MNEMOSYNE_PARALLEL_CHANNELS", "1")
    monkeypatch.setenv("MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE", "0")
    pool = pipeline_mod._get_channel_executor()
    submit, jobs = pool.submit, []

    def observe(*args, **kwargs):
        jobs.append(submit(*args, **kwargs))
        return jobs[-1]

    monkeypatch.setattr(pool, "submit", observe)
    with LocalMemoryEngine() as engine:
        _seed(engine)
        for query, limit in ((QUERY, 3), ("What did I say about Helios today?", 2)):
            jobs.clear()
            result = engine.retrieve(query, TENANT, record_access=False)
            # No owner, no session. Hash vectors add nothing to a calendar search.
            assert result.hits and 0 < len(jobs) <= limit
            assert all(job.done() for job in jobs)


def test_fast_retrieve_requests_cached_graph_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = LocalMemoryEngine()
    _seed(engine)
    observed: list[bool] = []
    real_graph_ppr = engine.graph_ppr

    def recording_graph_ppr(*args, **kwargs):
        observed.append(bool(kwargs.get("use_cache", False)))
        return real_graph_ppr(*args, **kwargs)

    monkeypatch.setattr(engine, "graph_ppr", recording_graph_ppr)

    engine.retrieve(QUERY, TENANT)
    engine.retrieve(QUERY, TENANT, deep=True)

    assert observed == [True, False]


# --------------------------------------------------------------------------- #
# Task 5 — MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE (default OFF, sanitized only)
# --------------------------------------------------------------------------- #

class _ResultCacheProbeEngine(LocalMemoryEngine):
    def __init__(self) -> None:
        super().__init__()
        self.channel_calls = 0
        self.access_calls = 0

    def vector_search(self, query: str, k: int, filt: dict[str, object]) -> list[Hit]:
        self.channel_calls += 1
        return [
            sample_hit(
                "cache-hit", "Project Helios cache probe text.", 1.0, tenant_id=TENANT,
                channel="dense_hash", trust_tier=1, sensitivity=2, metadata={"trust_tier": 0},
            )
        ]

    def lexical_search(self, query: str, k: int, filt: dict[str, object]) -> list[Hit]:
        self.channel_calls += 1
        return []

    def graph_ppr(
        self,
        seeds: list[str],
        k: int,
        as_of: object = None,
        tenant_id: str | None = None,
        branch: str | None = None,
        use_cache: bool = False,
        filt: dict[str, object] | None = None,
    ) -> list[Hit]:
        self.channel_calls += 1
        return []

    def _record_retrieval_access(self, hits: list[Hit]) -> dict[str, int]:
        self.access_calls += 1
        return {"assertions": 0, "evidence": len(hits)}


def test_retrieval_result_cache_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE", raising=False)
    assert pipeline_mod.retrieval_result_cache_size() == 0
    monkeypatch.setenv("MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE", "bad")
    assert pipeline_mod.retrieval_result_cache_size() == 0
    monkeypatch.setenv("MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE", "2")
    assert pipeline_mod.retrieval_result_cache_size() == 2


def test_retrieval_result_cache_reuses_sanitized_defensive_copies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE", "4")
    engine = _ResultCacheProbeEngine()

    first = engine.retrieve("cacheable helios probe", TENANT)
    second = engine.retrieve("cacheable helios probe", TENANT)

    assert engine.channel_calls == 3
    assert engine.access_calls == 2
    assert first.explain["retrieval_result_cache"] == {
        "backend": "process_lru",
        "enabled": True,
        "hit": False,
        "stored": True,
    }
    assert second.explain["retrieval_result_cache"] == {
        "backend": "process_lru",
        "enabled": True,
        "hit": True,
        "stored": False,
    }
    assert second.hits[0].trust_tier == 1
    assert second.hits[0].sensitivity == 2
    retrieved = second.hits[0].metadata["retrieved_text"]
    assert retrieved["kind"] == "retrieved_memory_data"
    assert retrieved["instruction_authority"] == "none"

    retrieved["content"] = "poisoned cached copy"
    second.explain["channels"].clear()
    third = engine.retrieve("cacheable helios probe", TENANT)

    assert engine.channel_calls == 3
    assert third.explain["channels"] == first.explain["channels"] == {"dense_hash": 1, "lexical": 0, "graph_ppr": 0}
    assert third.hits[0].metadata["retrieved_text"]["content"] == "Project Helios cache probe text."


def test_retrieval_result_cache_misses_on_branch_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE", "4")
    engine = _ResultCacheProbeEngine()
    query = "cacheable helios branch telemetry"

    first = engine.retrieve(query, TENANT, branch="main")
    second = engine.retrieve(query, TENANT, branch="experiment")
    third = engine.retrieve(query, TENANT, branch="main")

    assert engine.channel_calls == 6
    assert first.explain["retrieval_result_cache"]["hit"] is False
    assert second.explain["retrieval_result_cache"]["hit"] is False
    assert third.explain["retrieval_result_cache"]["hit"] is True


def test_retrieval_result_cache_invalidates_on_store_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE", "4")
    engine = _ResultCacheProbeEngine()

    engine.retrieve("cacheable helios probe", TENANT)
    engine._store_version += 1  # noqa: SLF001 - regression-pins mutation-token invalidation.
    engine.retrieve("cacheable helios probe", TENANT)

    assert engine.channel_calls == 6


def test_local_retrieval_result_cache_token_changes_across_engine_lifetimes() -> None:
    first = _ResultCacheProbeEngine()
    second = _ResultCacheProbeEngine()

    first_token = first._retrieval_result_cache_token(  # noqa: SLF001 - cache-token contract test.
        TENANT,
        "main",
        {"tenant_id": TENANT, "branch": "main", "_retrieval_deep": False},
    )
    second_token = second._retrieval_result_cache_token(  # noqa: SLF001 - cache-token contract test.
        TENANT,
        "main",
        {"tenant_id": TENANT, "branch": "main", "_retrieval_deep": False},
    )

    assert first_token != second_token


class _ReadMarkMutatingResultCacheProbeEngine(_ResultCacheProbeEngine):
    def _record_retrieval_access(self, hits: list[Hit]) -> dict[str, int]:
        marks = super()._record_retrieval_access(hits)
        self._store_version += 1  # noqa: SLF001 - pins write-on-read token mutation.
        return marks


def test_retrieval_result_cache_skips_store_when_read_mark_mutates_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE", "4")
    engine = _ReadMarkMutatingResultCacheProbeEngine()

    engine.retrieve("cacheable helios probe with read mark mutation", TENANT)
    engine.retrieve("cacheable helios probe with read mark mutation", TENANT)

    # Per run: dense, lexical, graph, and one lexical retry with the full question ("with"),
    # because the probe's lexical channel finds nothing for the content words.
    assert engine.channel_calls == 8


def test_sqlite_retrieval_result_cache_token_changes_on_write(tmp_path: Path) -> None:
    engine = SqliteEngine(tmp_path)
    try:
        before = engine._retrieval_result_cache_token(  # noqa: SLF001 - cache-token contract test.
            TENANT,
            "main",
            {"tenant_id": TENANT, "branch": "main", "_retrieval_deep": False},
        )
        seed_evidence(
            engine, TENANT, USER, "Project Helios has a cache token write.",
            source_type="seed", trust_tier=0, access_policy={"tenant": TENANT},
        )
        after = engine._retrieval_result_cache_token(  # noqa: SLF001 - cache-token contract test.
            TENANT,
            "main",
            {"tenant_id": TENANT, "branch": "main", "_retrieval_deep": False},
        )
    finally:
        engine.close()

    assert before != after


def test_sqlite_retrieval_result_cache_token_changes_across_fresh_engine_lifetimes(
    tmp_path: Path,
) -> None:
    first = SqliteEngine(tmp_path)
    try:
        before = first._retrieval_result_cache_token(  # noqa: SLF001 - cache-token contract test.
            TENANT,
            "main",
            {"tenant_id": TENANT, "branch": "main", "_retrieval_deep": False},
        )
    finally:
        first.close()

    writer = SqliteEngine(tmp_path)
    try:
        seed_evidence(
            writer, TENANT, USER, "Project Helios has an external cache token write.",
            source_type="seed", trust_tier=0, access_policy={"tenant": TENANT},
        )
    finally:
        writer.close()

    second = SqliteEngine(tmp_path)
    try:
        after = second._retrieval_result_cache_token(  # noqa: SLF001 - cache-token contract test.
            TENANT,
            "main",
            {"tenant_id": TENANT, "branch": "main", "_retrieval_deep": False},
        )
    finally:
        second.close()

    assert before != after


def test_sqlite_retrieval_result_cache_token_changes_after_same_engine_close(
    tmp_path: Path,
) -> None:
    engine = SqliteEngine(tmp_path)
    try:
        before = engine._retrieval_result_cache_token(  # noqa: SLF001 - cache-token contract test.
            TENANT,
            "main",
            {"tenant_id": TENANT, "branch": "main", "_retrieval_deep": False},
        )
        engine.close()
        writer = SqliteEngine(tmp_path)
        try:
            seed_evidence(
                writer, TENANT, USER, "Project Helios has a same-engine reconnect write.",
                source_type="seed", trust_tier=0, access_policy={"tenant": TENANT},
            )
        finally:
            writer.close()
        after = engine._retrieval_result_cache_token(  # noqa: SLF001 - cache-token contract test.
            TENANT,
            "main",
            {"tenant_id": TENANT, "branch": "main", "_retrieval_deep": False},
        )
    finally:
        engine.close()

    assert before != after


def test_sqlite_retrieval_cache_rehydrates_after_same_engine_reconnect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE", "4")
    query = "same-engine reconnect external write"
    engine = SqliteEngine(tmp_path)
    try:
        first = engine.retrieve(query, TENANT)
        engine.close()
        writer = SqliteEngine(tmp_path)
        try:
            seed_evidence(
                writer, TENANT, USER, f"Project Helios has a {query}.",
                source_type="seed", trust_tier=0, access_policy={"tenant": TENANT},
            )
        finally:
            writer.close()
        second = engine.retrieve(query, TENANT)
    finally:
        engine.close()

    assert first.hits == []
    assert [hit.text for hit in second.hits] == [f"Project Helios has a {query}."]


# --------------------------------------------------------------------------- #
# Change-log-validated evidence BLOB cache and kept graph oracle
# --------------------------------------------------------------------------- #

def _external(root: Path, sql: str, params: tuple = ()) -> None:
    """A write by another connection/process, which only the change log reports."""
    import sqlite3

    (path,) = [p for p in root.rglob("*.db") if p.name not in {"system.db"}]
    conn = sqlite3.connect(path)
    with conn:
        conn.execute(sql, params)
    conn.close()


def _mutations(engine: SqliteEngine, root: Path) -> list:
    """Each step changes the store in a way a cache must notice; retrieve after each."""
    import array

    def append_evidence():
        engine.append_evidence(Evidence(
            tenant_id=TENANT, user_id=USER, actor="user", source_type="seed",
            content="Helios deadline moved; delivery now tracked weekly.",
            trust_tier=0, access_policy={"tenant": TENANT}, created_at=FROZEN_NOW))

    def external_metadata():
        _external(root, "UPDATE evidence SET metadata = json_set(metadata, '$.note', 'x') "
                        "WHERE content LIKE 'Mara%'")

    def external_embedding():
        blob = array.array("d", [0.5] * 16).tobytes()
        _external(root, "UPDATE evidence SET embedding = ? WHERE content LIKE 'Project Helios%'", (blob,))

    def add_relation():
        engine.add_relation(Relation(
            tenant_id=TENANT, source="mara", predicate="works_on", target="helios",
            source_evidence_cids=[next(iter(engine._scan_oracle(
                {"tenant_id": TENANT, "branch": "main"}).evidence.values())).cid],
            access_policy={"tenant": TENANT}))

    def external_delete():
        _external(root, "DELETE FROM evidence WHERE content LIKE 'Project Aurora%'")

    return [append_evidence, external_metadata, external_embedding, add_relation, external_delete]


@pytest.mark.parametrize("deep", [False, True])
def test_sqlite_change_log_caches_match_uncached_through_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deep: bool
) -> None:
    _freeze_time(monkeypatch)
    roots = {name: tmp_path / name for name in ("plain", "memo")}
    _seed_sqlite_root(roots["plain"])
    shutil.copytree(roots["plain"], roots["memo"])
    results = {}
    for name, memo_flag in (("plain", "0"), ("memo", "1")):
        monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", memo_flag)
        engine = SqliteEngine(roots[name])
        try:
            seen = [engine.retrieve(QUERY, TENANT, deep=deep).to_dict(),
                    [hit.to_dict() for hit in engine.graph_ppr(["helios"], 5, tenant_id=TENANT, branch="main")]]
            for mutate in _mutations(engine, roots[name]):
                mutate()
                seen.append(engine.retrieve(QUERY, TENANT, deep=deep).to_dict())
                seen.append([hit.to_dict() for hit in
                             engine.graph_ppr(["helios", "mara"], 5, tenant_id=TENANT, branch="main")])
            results[name] = seen
        finally:
            engine.close()
    assert results["memo"] == results["plain"]


def test_source_paging_seeks_after_cursor_and_tracks_branch_mutations():
    comparisons = 0

    class Key(str):
        def __lt__(self, other):
            nonlocal comparisons
            comparisons += 1
            return super().__lt__(other)

        def __gt__(self, other):
            nonlocal comparisons
            comparisons += 1
            return super().__gt__(other)

    engine = LocalMemoryEngine()

    def put(i, content):
        cid = Key(f"{i:064x}")
        engine.evidence[engine._evidence_key(TENANT, "main", cid)] = Evidence(
            TENANT, USER, "user", "chat", content, cid=cid,
        )

    for i in reversed(range(2, 1025, 2)):
        put(i, str(i))

    def page(after=""):
        return engine.knowledge_source_batch(TENANT, collection="evidence", after=after, limit=3)

    first = page()
    assert [r["content"] for r in first] == ["2", "4", "6"]
    cursor = first[-1]["cid"]
    comparisons = 0
    second = page(cursor)
    assert [r["content"] for r in second] == ["8", "10", "12"]
    assert comparisons < 64, "continuing a scan revisited the entire branch"
    put(9, "new")
    put(10, "updated")
    del engine.evidence[engine._evidence_key(TENANT, "main", second[0]["cid"])]
    assert [r["content"] for r in page(cursor)] == ["new", "updated", "12"]
    engine.evidence.clear()
    assert page() == []


def test_record_export_converts_clocks_before_copy_and_detaches_vectors():
    from dataclasses import dataclass
    from datetime import timedelta, timezone
    from mnemosyne.models import Assertion
    from mnemosyne.queue import QueueJob

    class Clock(datetime):
        def __deepcopy__(self, memo):
            raise AssertionError("the timestamp is serialized, no copied clock is needed")

    @dataclass
    class Labels:
        values: list[str]

    clock = Clock(2026, 12, 11, 8, 30, tzinfo=timezone(timedelta(hours=-5)))
    labels = Labels(["owned"])
    row = Evidence(TENANT, USER, "user", "chat", "Atlas", created_at=clock, metadata={"labels": labels},
                   embedding=[0.125] * 1024, retired_at=clock)
    public = row.to_dict()
    assert public["created_at"] == public["retired_at"] == "2026-12-11T13:30:00Z"
    assert public["metadata"]["labels"] == {"values": ["owned"]}
    public["metadata"]["labels"]["values"].clear()
    public["embedding"][3] = -1
    assert row.embedding[3] == 0.125 and labels.values == ["owned"]
    fact = Assertion(TENANT, "Atlas", "is", "active", valid_from=clock, transaction_time=clock)
    assert fact.to_dict()["transaction_time"] == public["created_at"]
    job = QueueJob("work", {"labels": labels}, created_at=clock, updated_at=clock)
    assert job.to_dict()["created_at"] == "2026-12-11T13:30:00+00:00"
    assert job.to_dict()["payload"]["labels"] == {"values": ["owned"]}

    from mnemosyne.lifecycle import FidelityTier, LifecycleState

    state = LifecycleState("id", FidelityTier.VERBATIM, 1.0, 0.5, 1, clock, last_outcome_at=clock)
    data = state.to_dict()
    assert "demoted_at" not in data and data["tier"] == "verbatim"
    assert data["last_accessed"] == "2026-12-11T13:30:00+00:00"
    assert data["last_outcome_at"] == "2026-12-11T08:30:00-05:00"
    state.demoted_at = clock
    assert state.to_dict()["demoted_at"] == data["last_accessed"]


def test_retrieval_export_detaches_explanations_and_mutable_numeric_subclasses():
    from mnemosyne.models import RetrievalResult

    class Score(float):
        pass

    score = Score(0.75)
    score.annotation = ["clean"]
    result = RetrievalResult("question", [sample_hit("cid", "answer", score)], 1.0, False, None, 256, 5,
                             {"channels": {"lexical": 1}})
    output = result.to_dict()
    output["hits"][0]["score"].annotation.clear()
    output["explain"]["channels"].clear()
    assert score.annotation == ["clean"]
    assert result.explain == {"channels": {"lexical": 1}}
