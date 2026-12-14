"""Tests for Incremental O(1) PassageGraph and PassageIndex maintenance."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from datetime import datetime, timezone

import pytest

from mnemosyne import text
from mnemosyne.passages import (
    PassageGraph,
    PassageIndex,
    PassageRecord,
    rank_passages,
)
from tests.records import sample_hit


def test_passage_record_creation_and_defaults():
    rec = PassageRecord(
        passage_id="p1",
        text="The quick brown fox jumps over the lazy dog.",
        tenant_id="tenant-a",
        branch="main",
        metadata={"session_id": "s1"},
        sensitivity=0,
        disclosable=True,
    )
    assert rec.passage_id == "p1"
    assert rec.text == "The quick brown fox jumps over the lazy dog."
    assert rec.tenant_id == "tenant-a"
    assert rec.branch == "main"
    assert rec.disclosable is True
    assert rec.metadata["session_id"] == "s1"


def test_passage_index_incremental_add_text_ranking_parity():
    """Verify bit-for-bit identical ranking and BM25 scores between full rebuild and add_text."""
    initial_texts = (
        "Alice loves baking artisanal sourdough bread with rye flour.",
        "Bob drives an electric vehicle to work every day.",
        "Charlie enjoys mountain hiking and landscape photography in Colorado.",
        "Diana plays classical piano and violin in a local chamber orchestra.",
    )
    new_texts = (
        "Evan studies quantum mechanics and computational linear algebra.",
        "Fiona cultivates organic heirloom tomatoes and basil in her garden.",
    )
    all_texts = initial_texts + new_texts

    # Cold full build
    cold_index = PassageIndex(all_texts)

    # Incremental build
    incremental_index = PassageIndex(initial_texts)
    for t in new_texts:
        incremental_index.add_text(t)

    assert len(incremental_index.texts) == len(cold_index.texts)
    assert incremental_index.texts == cold_index.texts
    assert incremental_index.lengths == cold_index.lengths
    assert abs(incremental_index.average_length - cold_index.average_length) < 1e-9

    test_queries = [
        "sourdough bread baking",
        "quantum physics and algebra",
        "gardening heirloom tomatoes",
        "classical orchestra piano",
        "electric car daily commute",
    ]

    for q in test_queries:
        cold_scores = cold_index.scores(q)
        inc_scores = incremental_index.scores(q)
        assert set(cold_scores.keys()) == set(inc_scores.keys())
        for idx in cold_scores:
            assert abs(cold_scores[idx] - inc_scores[idx]) < 1e-9, (
                f"Score mismatch for query '{q}' at index {idx}: cold={cold_scores[idx]} vs inc={inc_scores[idx]}"
            )


def test_pure_append_does_not_rescan_historical_lengths(monkeypatch):
    monkeypatch.setattr(text, "NATIVE", None)
    index = PassageIndex(["user: orchard", "user: violet"])

    class AppendOnly(list):
        def __getitem__(self, key):
            raise AssertionError("an append read historical lengths")

        def __iter__(self):
            raise AssertionError("an append rescanned all lengths")

    index._py_lengths = AppendOnly(index.lengths)
    index._py_user_lengths = AppendOnly(index.user_lengths)
    index.add_text("user: orchard saffron")
    cold = PassageIndex(index.texts)
    assert index.average_length == cold.average_length
    assert index.average_user_length == cold.average_user_length


def test_replacing_passages_rebuilds_scores_and_graph():
    index = PassageIndex(["violet orchard"], session_ids=["s"])
    assert index.scores("violet")[0] > 0
    assert index.passage_graph._total_passages == 1
    index.texts = ["lemon station", "silver tram"]
    assert index.scores("violet").get(0, 0) == 0
    assert index.scores("silver")[1] > 0
    assert index.passage_graph._total_passages == 2


def test_persistent_append_reuses_only_an_authorized_prefix(tmp_path, monkeypatch):
    from mnemosyne.passages import _load_passage_sidecar, passage_sidecar_files

    if text.NATIVE is None:
        pytest.skip("native kernel not built")
    monkeypatch.setenv("MNEMOSYNE_PASSAGE_SIDECAR", "1")
    owner = SimpleNamespace(root_dir=tmp_path, _store_version=1)
    rows = [sample_hit(str(i), f"Garden train {i}", 0) for i in range(2)]
    assert rank_passages(owner, "train", rows, 1)
    [path] = passage_sidecar_files(owner)
    first = path.read_bytes()
    owner._store_version += 1
    rows.append(sample_hit("extra", "User: saffron orchard", 0))
    expected = rank_passages(owner, "saffron", rows, 2)
    assert [h.id for h in expected] == ["extra"]
    assert path.read_bytes() == first

    ids, texts = [h.id for h in rows], [h.text for h in rows]
    assert _load_passage_sidecar(path, 2, ids, texts) is not None
    assert _load_passage_sidecar(path, 2, ["other", *ids[1:]], texts) is None
    assert _load_passage_sidecar(path, 2, ids, ["Redacted", *texts[1:]]) is None
    restarted = SimpleNamespace(root_dir=tmp_path, _store_version=2)
    assert rank_passages(restarted, "saffron", rows, 2) == expected
    assert rank_passages(restarted, "train", rows, 4) == rank_passages(object(), "train", rows, 4)
    rows.extend(sample_hit(str(i), f"Orchard train {i}", 0) for i in range(3, 64))
    assert rank_passages(restarted, "orchard", rows, 2) == rank_passages(object(), "orchard", rows, 2)
    assert path.read_bytes() != first


@pytest.mark.parametrize("pure", [False, True], ids=["native", "python"])
def test_concurrent_read_does_not_see_another_callers_append(monkeypatch, pure):
    if pure:
        monkeypatch.setattr(text, "NATIVE", None)
    elif text.NATIVE is None:
        pytest.skip("native kernel not built")
    owner = SimpleNamespace()
    public = [sample_hit("a", "yellow train", 0.0)]
    extra = sample_hit("b", "secret orchard", 0.0)
    expected = rank_passages(owner, "orchard train", public, 1)
    assert [h.id for h in expected] == ["a"]
    index = owner._passage_bm25_index
    started, release = Event(), Event()
    prepare = index._prepare_query_weights

    def pause(query):
        if query == "orchard train":
            started.set()
            assert release.wait(10)
        return prepare(query)

    monkeypatch.setattr(index, "_prepare_query_weights", pause)
    with ThreadPoolExecutor(1) as pool:
        restricted = pool.submit(rank_passages, owner, "orchard train", public, 1)
        try:
            assert started.wait(10)
            allowed = rank_passages(owner, "secret", [*public, extra], 1)
        finally:
            release.set()
        assert [h.id for h in allowed] == ["b"]
        assert restricted.result() == expected


def test_passage_graph_add_remove_and_compaction():
    """Test PassageGraph maintenance, live IDF tracking, and dynamic drift compaction."""
    graph = PassageGraph()
    assert graph._total_passages == 0

    p1 = PassageRecord(
        passage_id="p1",
        text="Apples and oranges are delicious fresh fruits.",
        tenant_id="t1",
        branch="main",
    )
    p2 = PassageRecord(
        passage_id="p2",
        text="Oranges contain high amounts of vitamin C.",
        tenant_id="t1",
        branch="main",
    )
    p3 = PassageRecord(
        passage_id="p3",
        text="Bananas and apples make a healthy morning breakfast smoothie.",
        tenant_id="t1",
        branch="main",
    )

    graph.add_passage(p1)
    graph.add_passage(p2)
    graph.add_passage(p3)

    assert graph._total_passages == 3
    # Live IDF: 'oranges' appears in 2 of 3 docs, 'apples' in 2 of 3, 'smoothie' in 1 of 3
    idf_oranges = graph.get_live_idf("oranges")
    idf_smoothie = graph.get_live_idf("smoothie")
    assert idf_smoothie > idf_oranges, "Rare term 'smoothie' should have higher IDF than 'oranges'"

    # Compaction check: mutations = 3, total = 3 -> drift = 1.0 >= 0.25
    compacted = graph.check_and_compact(drift_threshold=0.25)
    assert compacted is True
    assert graph._mutations_since_compaction == 0

    # Below threshold
    compacted_again = graph.check_and_compact(drift_threshold=0.25)
    assert compacted_again is False

    # Remove passage
    graph.remove_passage("p2")
    assert graph._total_passages == 2
    assert "p2" not in graph._passage_records
    # Invalidation
    graph.invalidate_for_mutation("t1", "main")
    assert graph._branch_watermarks[("t1", "main")] > 0


def test_rank_passages_reuses_cached_index_incrementally():
    """Verify rank_passages reuses owner's PassageIndex and appends texts incrementally."""
    class DummyOwner:
        pass

    owner = DummyOwner()
    dt1 = datetime(2023, 5, 1, 12, 0, tzinfo=timezone.utc)
    dt2 = datetime(2023, 5, 2, 12, 0, tzinfo=timezone.utc)
    dt3 = datetime(2023, 5, 3, 12, 0, tzinfo=timezone.utc)

    cands_initial = [
        sample_hit(
            "c1", "First session discussing project architecture and microservices.", 1.0, channel="test",
            metadata={"created_at": dt1},
        ),
        sample_hit(
            "c2", "Second session configuring Docker containers and continuous integration.", 1.0,
            channel="test", metadata={"created_at": dt2},
        ),
    ]

    ranked1 = rank_passages(owner, "project architecture", cands_initial, k=5)
    assert len(ranked1) == 1
    cached_idx = getattr(owner, "_passage_bm25_index", None)
    assert cached_idx is not None
    assert len(cached_idx.texts) == 2

    # Append a 3rd candidate
    cands_extended = list(cands_initial) + [
        sample_hit(
            "c3", "Third session on Kubernetes orchestration and cloud deployments.", 1.0, channel="test",
            metadata={"created_at": dt3},
        )
    ]

    ranked2 = rank_passages(owner, "Kubernetes orchestration", cands_extended, k=5)
    assert len(ranked2) == 1
    # Check that owner index was incrementally grown, not re-allocated
    assert getattr(owner, "_passage_bm25_index") is cached_idx
    assert len(cached_idx.texts) == 3
    assert isinstance(cached_idx._texts, list)
    assert getattr(owner, "_passage_graph") is cached_idx.passage_graph
    assert cached_idx.passage_graph._total_passages == 3


def test_passage_graph_add_duplicate_passage_id_replacement():
    """Verify that adding a passage with an existing passage_id cleanly replaces it without inflating counts."""
    g = PassageGraph()
    p1 = PassageRecord("p-duplicate", "initial distinct alpha beta words", tenant_id="tenant-x", branch="main")
    g.add_passage(p1)

    assert g._total_passages == 1
    assert len(g._passage_records) == 1
    assert g._doc_frequencies["alpha"] == 1
    assert g._doc_frequencies["beta"] == 1

    # Re-add with same ID but different text
    p2 = PassageRecord("p-duplicate", "updated gamma delta words", tenant_id="tenant-x", branch="main")
    g.add_passage(p2)

    assert g._total_passages == 1
    assert len(g._passage_records) == 1
    assert g._passage_records["p-duplicate"].text == "updated gamma delta words"
    # Old unique tokens must be cleaned up
    assert "alpha" not in g._doc_frequencies
    assert "beta" not in g._doc_frequencies
    # New unique tokens must be tracked
    assert g._doc_frequencies["gamma"] == 1
    assert g._doc_frequencies["delta"] == 1
    # Shared token count must remain 1, not 2
    assert g._doc_frequencies["words"] == 1

    # Remove passage
    g.remove_passage("p-duplicate")
    assert g._total_passages == 0
    assert len(g._passage_records) == 0
    assert len(g._doc_frequencies) == 0

    # Redundant remove must be a no-op, not decrement below 0
    g.remove_passage("p-duplicate")
    assert g._total_passages == 0
    assert len(g._passage_records) == 0

