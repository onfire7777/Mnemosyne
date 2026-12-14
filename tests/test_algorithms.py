# tests/test_algorithms.py
"""Shared retrieval-algorithm module: characterization + delegation tests."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from mnemosyne.algorithms import interleave_fusion, rrf_fuse

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.postgres_engine import PostgresEngine
from mnemosyne.retrieval import Hit


def _hit(kind: str, id_: str, score: float, channel: str) -> Hit:
    return Hit(
        kind=kind,
        id=id_,
        tenant_id="tenant-a",
        branch="main",
        text=f"text-{id_}",
        score=score,
        channel=channel,
    )


def _sample_lists() -> list[list[Hit]]:
    dense = [_hit("evidence", "a", 0.9, "dense_hash"), _hit("evidence", "b", 0.7, "dense_hash")]
    lexical = [_hit("evidence", "b", 3.0, "lexical"), _hit("evidence", "c", 1.0, "lexical")]
    graph: list[Hit] = []
    return [dense, lexical, graph]


@pytest.mark.parametrize("backend, annotated", [(LocalMemoryEngine, False), (PostgresEngine, True)])
def test_rrf_sums_reciprocal_ranks_and_keeps_each_backends_channel_contract(backend, annotated):
    engine = backend() if backend is LocalMemoryEngine else backend("unused")
    lists = _sample_lists()
    # Dense puts a first, lexical puts b first. Only b occurs in both.
    hits = engine._rrf(lists, k=3)
    scale = engine.policy.rrf_k
    assert [h.id for h in hits] == ["b", "a", "c"]
    assert [h.score for h in hits] == pytest.approx([1 / (scale + 1) + 1 / (scale + 2),
                                                     1 / (scale + 1), 1 / (scale + 2)])
    assert hits[0].channel == "dense_hash+lexical"
    if annotated:
        assert hits[0].metadata["channels"] == ["dense_hash", "lexical"]
        assert hits[0].metadata["channel_scores"] == {"dense_hash": .7, "lexical": 3}
    else:
        assert hits[0].metadata == {}
    assert lists[1][0].metadata == {} and lists[1][0].score == 3


def test_rrf_duplicate_result_in_one_ranking_cannot_outvote_independent_channels():
    single = _hit("evidence", "echo", .9, "graph")
    other = _hit("evidence", "supported", .8, "dense")
    second = _hit("evidence", "supported", 3, "lexical")
    result = rrf_fuse([[single] * 5, [other], [second]], 2, rrf_k=60)
    assert [(h.id, h.score) for h in result] == [("supported", 2 / 61), ("echo", 1 / 61)]


@pytest.mark.parametrize("rrf_k", [-1, float("inf"), float("nan")])
def test_rrf_rejects_invalid_rank_constants(rrf_k):
    with pytest.raises(ValueError):
        rrf_fuse(_sample_lists(), 3, rrf_k=rrf_k)


def test_u_curve_order_interleaves_front_back():
    from mnemosyne.algorithms import u_curve_order

    hits = [_hit("evidence", str(i), 1.0 - i * 0.1, "lexical") for i in range(5)]
    ordered = u_curve_order(hits)
    assert [h.id for h in ordered] == ["0", "2", "4", "3", "1"]


def test_fit_budget_skips_items_over_budget_and_reports_usage():
    from mnemosyne.algorithms import fit_budget
    from mnemosyne.text import approx_tokens

    small = _hit("evidence", "s", 1.0, "lexical")
    small.text = "tiny"
    big = _hit("evidence", "b", 0.9, "lexical")
    big.text = "x" * 4000
    kept, used = fit_budget([big, small], budget=approx_tokens("tiny") + 1)
    assert [h.id for h in kept] == ["s"]
    assert used == approx_tokens("tiny")


def test_even_u_curve_puts_two_strongest_at_opposite_ends_without_changing_input():
    hits = [_hit("evidence", str(i), 1 - i / 10, "lexical") for i in range(6)]
    assert [h.id for h in LocalMemoryEngine._u_curve_order(hits)] == list("024531")
    assert [h.id for h in hits] == list("012345")
    assert LocalMemoryEngine._fit_budget(hits, 0) == ([], 0)


def test_ppr_power_iteration_constants_and_ranking():
    from mnemosyne.algorithms import ppr_power_iteration

    adjacency = {"seed": ["a", "b"], "a": ["b"], "b": [], "island": []}
    ranks = ppr_power_iteration(adjacency, lambda n: n == "seed")
    # b receives mass from both seed and a -> outranks a; island gets nothing
    assert ranks["b"] > ranks["a"] > 0.0
    assert ranks.get("island", 0.0) == 0.0
    # teleport keeps the seed's own rank anchored at >= 0.15
    assert ranks["seed"] >= 0.15


def test_ppr_power_iteration_is_deterministic():
    from mnemosyne.algorithms import ppr_power_iteration

    adjacency = {"s": ["x", "y"], "x": ["y"], "y": ["x"]}
    r1 = ppr_power_iteration(adjacency, lambda n: n == "s")
    r2 = ppr_power_iteration(adjacency, lambda n: n == "s")
    assert r1 == r2


def test_ppr_power_iteration_defaults_are_pinned_exactly():
    """teleport MUST be the literal 0.15: 1.0 - 0.85 != 0.15 in IEEE-754.

    These defaults are load-bearing for cross-engine bit parity (plan §Global
    Constraints) and for the Phase-1 native kernel, which must mirror the
    literal, never derive it.
    """
    from mnemosyne.algorithms import ppr_power_iteration

    # ``closed`` selects an equal-by-construction evaluation order for an adjacency whose
    # every neighbour is a key (see algorithms._ppr_power_iteration_closed); it defaults to
    # False, so the pinned numeric constants below are what an unqualified call uses.
    assert ppr_power_iteration.__kwdefaults__ == {
        "iterations": 12,
        "damping": 0.85,
        "teleport": 0.15,
        "closed": False,
    }
    assert ppr_power_iteration.__kwdefaults__["teleport"] != 1.0 - 0.85


def test_mmr_select_matches_local_engine_mmr():
    from mnemosyne.algorithms import mmr_select

    engine = LocalMemoryEngine()
    hits = [_hit("evidence", str(i), 0.5 + i * 0.1, "lexical") for i in range(4)]
    for h in hits:
        h.text = f"unique text {h.id}"
    expected = engine._mmr("some query", list(hits), k=3)
    query_vec = engine.adapters.embedding.embed("some query")
    actual = mmr_select(
        list(hits), 3,
        query_vec=query_vec,
        embed_hit=lambda h: engine.adapters.embedding.embed(h.text),
        mmr_lambda=engine.policy.mmr_lambda,
    )
    assert [h.id for h in actual] == [h.id for h in expected]


def test_mmr_select_matches_postgres_private_mmr():
    """The Postgres `_mmr` hardcodes hashing_embedding for BOTH query and hit
    vectors (deliberately divergent from Local's security-gated sourcing,
    spec §4.0); mmr_select with those exact closures must reproduce it."""
    from mnemosyne.algorithms import mmr_select
    from mnemosyne.text import hashing_embedding

    fake_self = SimpleNamespace(policy=SimpleNamespace(mmr_lambda=0.7))
    hits = [_hit("evidence", str(i), 0.5 + i * 0.1, "lexical") for i in range(4)]
    for h in hits:
        h.text = f"unique text {h.id}"
    expected = PostgresEngine._mmr(fake_self, "some query", list(hits), k=3)
    actual = mmr_select(
        list(hits), 3,
        query_vec=hashing_embedding("some query"),
        embed_hit=lambda h: hashing_embedding(h.text),
        mmr_lambda=0.7,
    )
    assert [h.id for h in actual] == [h.id for h in expected]


def test_mmr_select_base_score_dominates_and_ties_are_first_wins():
    from mnemosyne.algorithms import mmr_select

    a = _hit("evidence", "a", 5.0, "lexical")
    b = _hit("evidence", "b", 5.0, "lexical")  # identical score: 'a' must win (input order)
    picked = mmr_select([a, b], 1, query_vec=[0.0], embed_hit=lambda h: None, mmr_lambda=0.7)
    assert picked[0].id == "a"


def test_mmr_select_missing_vector_means_zero_relevance_no_penalty():
    from mnemosyne.algorithms import mmr_select

    strong = _hit("evidence", "strong", 1.0, "lexical")
    weak = _hit("evidence", "weak", 0.0, "lexical")
    picked = mmr_select([weak, strong], 2, query_vec=[1.0], embed_hit=lambda h: None, mmr_lambda=0.7)
    assert {h.id for h in picked} == {"weak", "strong"}


def test_interleave_fusion_protects_semantic_rank1_near_twin():

    # Near-twin 'a' is rank 1 in dense, absent in lexical
    dense = [_hit("evidence", "a", 0.99, "dense_hash"), _hit("evidence", "b", 0.70, "dense_hash")]
    lexical = [_hit("evidence", "b", 3.00, "lexical"), _hit("evidence", "c", 1.00, "lexical")]

    # Under RRF, 'b' starves 'a'
    rrf_result = rrf_fuse([dense, lexical], k=2, rrf_k=60.0)
    assert rrf_result[0].id == "b"

    # Under interleave_fusion, 'a' is preserved at rank 1
    interleaved = interleave_fusion([dense, lexical], k=2)
    assert interleaved[0].id == "a"
    assert interleaved[1].id == "b"
    assert interleaved[1].channel == "dense_hash+lexical"


def test_interleave_fusion_round_robin_and_dedup():

    list1 = [_hit("evidence", "1", 1.0, "ch1"), _hit("evidence", "2", 0.8, "ch1")]
    list2 = [_hit("evidence", "3", 2.0, "ch2"), _hit("evidence", "1", 1.5, "ch2")]
    list3 = [_hit("evidence", "4", 0.5, "ch3")]

    fused = interleave_fusion([list1, list2, list3], k=5)
    # Turn 1: 1 from list1, 3 from list2, 4 from list3
    # Turn 2: 2 from list1, 1 from list2 (already seen -> merged channel), nothing from list3
    assert [h.id for h in fused] == ["1", "3", "4", "2"]
    h1 = next(h for h in fused if h.id == "1")
    assert h1.channel == "ch1+ch2"
    assert [h.score for h in fused] == [1.0, 0.5, 1.0 / 3.0, 0.25]


def test_interleave_fusion_empty_and_zero_k():

    assert interleave_fusion([], k=5) == []
    assert interleave_fusion([[]], k=5) == []
    assert interleave_fusion([[_hit("evidence", "1", 1.0, "ch1")]], k=0) == []
    assert interleave_fusion([[_hit("evidence", "1", 1.0, "ch1")]], k=-1) == []


def test_interleave_fusion_annotates_channel_scores():

    list1 = [_hit("evidence", "a", 0.9, "ch1")]
    list2 = [_hit("evidence", "a", 2.5, "ch2")]

    fused = interleave_fusion([list1, list2], k=1, annotate_channel_scores=True)
    assert len(fused) == 1
    assert fused[0].metadata["channels"] == ["ch1", "ch2"]
    assert fused[0].metadata["channel_scores"] == {"ch1": 0.9, "ch2": 2.5}


@pytest.mark.parametrize("fuse", [interleave_fusion, rrf_fuse])
def test_fusion_does_not_merge_identities_across_tenants_or_branches(fuse):
    first = _hit('evidence', 'same', 1, 'lexical')
    other_tenant = _hit('evidence', 'same', 2, 'dense')
    other_tenant.tenant_id = 'tenant-b'
    other_branch = _hit('evidence', 'same', 3, 'graph')
    other_branch.branch = 'private'
    kwargs = {} if fuse is interleave_fusion else {"rrf_k": 60}
    result = fuse([[first], [other_tenant], [other_branch]], 3, **kwargs)
    assert [(h.tenant_id, h.branch, h.channel) for h in result] == [
        ('tenant-a', 'main', 'lexical'), ('tenant-b', 'main', 'dense'), ('tenant-a', 'private', 'graph')]


@pytest.mark.parametrize("fuse", [interleave_fusion, rrf_fuse])
def test_fusion_preserves_negative_scores_and_omits_nonfinite_annotations(fuse):
    kwargs = {} if fuse is interleave_fusion else {"rrf_k": 60}
    hits = [_hit('evidence', str(i), score, 'lexical') for i, score in enumerate([float('nan'), float('inf'), -4])]
    result = fuse([hits], 3, annotate_channel_scores=True, **kwargs)
    json.dumps([h.to_dict() for h in result], allow_nan=False)
    assert result[-1].metadata['channel_scores'] == {'lexical': -4}
    assert [h.metadata["channel_scores"] for h in result[:2]] == [{}, {}]
    if fuse is interleave_fusion:
        assert all(h.metadata["score_scale"] == "reciprocal_rank" for h in result)
    assert fuse([hits], -1, **kwargs) == []


@pytest.mark.parametrize("fuse", [interleave_fusion, rrf_fuse])
def test_fusion_bindings_cannot_mutate_an_inputs_citations_or_privacy(fuse):
    hit = _hit("evidence", "x", .7, "lexical")
    hit.metadata["privacy"] = {"redactions": ["name"]}
    hit.provenance.append("source")
    result, = fuse([[hit]], 1, **({} if fuse is interleave_fusion else {"rrf_k": 60}))
    result.metadata["privacy"]["redactions"].clear()
    result.provenance.append("revision")
    assert hit.metadata == {"privacy": {"redactions": ["name"]}}
    assert hit.provenance == ["source"]


def test_rrf_only_materializes_the_requested_prefix():
    class TrackedCitations(list):
        copies = 0

        def __iter__(self):
            TrackedCitations.copies += 1
            return super().__iter__()

    hits = [_hit("assertion", str(i), 1, "graph") for i in range(200)]
    for hit in hits:
        hit.provenance = TrackedCitations(["a", "b"])
    result = rrf_fuse([hits], 2, rrf_k=60)
    assert [(h.id, h.provenance) for h in result] == [("0", ["a", "b"]), ("1", ["a", "b"])]
    assert TrackedCitations.copies <= 2
