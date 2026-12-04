"""Focused regressions for the pipeline-ranking batch (fusion, rerank, bridge, dedup)."""

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion, Evidence, Hit
from mnemosyne.policy import OperatingPolicy
from mnemosyne.retrieval import LocalSimilarityReranker
from mnemosyne.sqlite_engine import SqliteEngine


AT = "2026-10-22T12:00:00Z"
ROLES = {
    "dentist": "Okafor", "plumber": "Brandvold", "landlord": "Ishikawa", "accountant": "Petrakis",
    "barber": "Lindqvist", "mechanic": "Oyelaran", "tutor": "Castellanos", "vet": "Hargreave",
}


def append(engine, text, **kwargs):
    return engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="document",
        content=text, trust_tier=0, access_policy={"tenant": "t"}, **kwargs,
    ))


def assertion(engine, subject, predicate, obj, cid):
    return engine.upsert_assertion(Assertion(
        tenant_id="t", user_id="u", subject=subject, predicate=predicate, object=obj,
        status="active", source_evidence_cids=[cid], access_policy={"tenant": "t"},
    ))


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    policy = OperatingPolicy(top_k=5)
    value = (SqliteEngine(tmp_path / "db", policy=policy) if request.param == "sqlite"
             else LocalMemoryEngine(policy=policy))
    yield value
    if request.param == "sqlite":
        value.close()


def retrieve(engine, query, **kwargs):
    filt = {"evaluated_at": AT, **kwargs.pop("filt", {})}
    return engine.retrieve(query, tenant_id="t", filt=filt, record_access=False, **kwargs)


def hit(hit_id, text, score=1.0, **metadata):
    return Hit(id=hit_id, kind="evidence", tenant_id="t", branch="main", text=text, score=score,
               channel="lexical", provenance=[hit_id], metadata=metadata)


def test_mixed_route_rerank_keeps_the_rare_answer_term_first(engine):
    gold = {}
    for index, (role, name) in enumerate(ROLES.items()):
        cid = append(engine, f"My {role} is Dr {name}, whose office is on the far side of town.")
        gold[role] = {cid}
        if index % 2 == 0:
            gold[role].add(assertion(engine, f"my {role}", "is", f"Dr {name}", cid))
    for number in range(24):
        append(engine, f"What is the name of the file, and what is my plan for the name tags on day {number}?")
    pet = append(engine, "The name of my pet is Miso.")
    assertion(engine, "user pet name", "is", "Miso", pet)
    for role, expected in gold.items():
        result = retrieve(engine, f"What is the name of my {role}?")
        assert "source_only_local_fallback" not in result.explain
        assert result.hits[0].id in expected, role
        assert result.abstained is False, role


def test_local_reranker_cosine_beats_one_generic_lexical_match():
    class Stub:
        def embed(self, text):
            return [1.0, 0.0] if "semantic" in text or "dentist" in text else [0.0, 1.0]

        def embed_many(self, texts):
            return [self.embed(text) for text in texts]

    ranked = LocalSimilarityReranker(embedding_provider=Stub()).rerank(
        "what is the name of my dentist",
        [hit("generic", "the name tags are in a drawer"), hit("near", "semantic neighbour without overlap")],
        k=2,
    )
    assert [item.id for item in ranked] == ["near", "generic"]


def test_rerank_seats_bridge_hit_after_its_seed_with_descending_scores():
    from mnemosyne.pipeline import _rerank_seating_bridges

    fused = [hit("seed", "Ilromisa reports to Bemimivul"), hit("hop2", "Bemimivul moved to Tarsenko"),
             *(hit(f"echo{n}", f"the manager will live stream now {n}") for n in range(5))]
    bridged = fused[1]
    ranked = _rerank_seating_bridges(
        LocalSimilarityReranker(), "Ilromisa manager live now", fused, k=2,
        bridge_after={("evidence", "seed"): [bridged]},
    )
    ids = [item.id for item in ranked]
    assert "hop2" not in [item.id for item in LocalSimilarityReranker().rerank("Ilromisa manager live now", fused, k=4)]
    assert ids[ids.index("seed") + 1] == "hop2"
    assert ranked[ids.index("hop2")].metadata["rerank_order"] == "after_bridge_seed"
    assert [item.score for item in ranked] == sorted((item.score for item in ranked), reverse=True)
    assert all("rerank" in item.channel for item in ranked)
