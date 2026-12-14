"""Graph restatement folding and source-only bridge hub bounds."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from mnemosyne._engine_common import (
    fold_restated_relation_hit,
    graph_ppr_seed_hash,
    restated_relation_fold_key,
)
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence, Hit, Relation
from mnemosyne.sqlite_engine import SqliteEngine

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _engines(tmp_path):
    engines = [LocalMemoryEngine(), SqliteEngine(tmp_path / "store")]
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if dsn:
        pytest.importorskip("psycopg")
        from mnemosyne.postgres_engine import PostgresEngine

        engines.append(PostgresEngine(dsn))
    return engines


def _evidence(tenant, content, **kw):
    return Evidence(
        tenant_id=tenant, user_id="u", actor="user", source_type="chat", content=content,
        trust_tier=kw.pop("trust_tier", 0), access_policy={"tenant": tenant}, **kw,
    )


def _relation(tenant, cid, predicate="breed", target="beagle", days=0):
    return Relation(
        tenant_id=tenant, source="Pepper", predicate=predicate, target=target,
        source_evidence_cids=[cid], access_policy={"tenant": tenant},
        valid_from=T0 + timedelta(days=days),
    )


def _restated_store(engine, tenant):
    first = engine.append_evidence(_evidence(tenant, "My dog Pepper is a beagle."))
    second = engine.append_evidence(_evidence(tenant, "Remember, my dog Pepper is a beagle."))
    old_id = engine.add_relation(_relation(tenant, first, days=0))
    new_id = engine.add_relation(_relation(tenant, second, days=1))
    other_id = engine.add_relation(_relation(tenant, first, predicate="is_a", target="dog"))
    # A second predicate on the same pair is a distinct fact on every engine.
    engine.add_relation(_relation(tenant, first, predicate="is", target="beagle"))
    return first, second, old_id, new_id, other_id


def test_restated_relations_fold_into_one_graph_hit_on_every_engine(tmp_path):
    for engine in _engines(tmp_path):
        tenant = f"t-{uuid4().hex[:8]}"
        first, second, old_id, new_id, other_id = _restated_store(engine, tenant)
        hits = [h for h in engine.graph_ppr(["pepper"], 8, tenant_id=tenant, branch="main")
                if h.kind == "relation"]
        triples = sorted((h.metadata["predicate"], h.metadata["target"]) for h in hits)
        assert triples == [("breed", "beagle"), ("is", "beagle"), ("is_a", "dog")], type(engine).__name__
        breed = next(h for h in hits if h.metadata["predicate"] == "breed")
        assert breed.id == new_id  # the newest restatement speaks
        assert breed.metadata["restated_relation_ids"] == [old_id]
        assert breed.provenance == [second, first]
        assert breed.metadata["source_evidence_cids"] == [second, first]


def test_restatement_fold_does_not_depend_on_k(tmp_path):
    # A copy found after the k-th slot still folds, so a smaller k (or a deeper cached
    # payload cut to k) never returns an older id with only part of the provenance.
    for engine in _engines(tmp_path):
        tenant = f"t-{uuid4().hex[:8]}"
        first, second, _old_id, new_id, _ = _restated_store(engine, tenant)
        for k in (1, 2):
            breed = next(h for h in engine.graph_ppr(["pepper"], k, tenant_id=tenant, branch="main")
                         if h.kind == "relation" and h.metadata["predicate"] == "breed")
            assert breed.id == new_id and breed.provenance == [second, first], (type(engine).__name__, k)


def test_postgres_graph_ties_follow_insertion_order_not_heap_layout(tmp_path):
    # beagle and dog tie in PPR; Local and SQLite break the tie by insertion order. Rewriting the
    # beagle rows moves their tuples behind dog's, which an unordered scan would then return first.
    engine = next((e for e in _engines(tmp_path) if type(e).__name__ == "PostgresEngine"), None)
    if engine is None:
        pytest.skip("needs MNEMOSYNE_POSTGRES_DSN")
    from mnemosyne.ids import stable_uuid

    tenant = f"t-{uuid4().hex[:8]}"
    _first, _second, _old_id, new_id, _ = _restated_store(engine, tenant)
    db_tenant = stable_uuid("tenant", tenant)
    with engine.connect() as conn, conn.cursor() as cur:
        engine._set_tenant(cur, db_tenant)
        cur.execute("UPDATE relations SET weight = weight WHERE tenant_id = %s AND target = 'beagle'", (db_tenant,))
        assert cur.rowcount == 3
    top = engine.graph_ppr(["pepper"], 1, tenant_id=tenant, branch="main")
    assert [(h.kind, h.metadata["predicate"], h.id) for h in top] == [("relation", "breed", new_id)]


def test_graph_ties_follow_insertion_order_for_relations_one_transaction_wrote(tmp_path):
    # branch() copies every relation in one transaction and merge lands them in one: on Postgres they share
    # recorded_at, so a tie between them must still follow the order Local inserted them in, not their random ids.
    targets = ["beagle", "dog", "park", "ball", "bone", "lake", "sofa", "cat"]
    rex_targets = [f"rex's {target}" for target in reversed(targets)]
    orders = {}
    for engine in _engines(tmp_path):
        tenant = f"t-{uuid4().hex[:8]}"
        cid = engine.append_evidence(_evidence(tenant, "Pepper and Rex facts."))
        for i, target in enumerate(targets):
            engine.add_relation(_relation(tenant, cid, predicate=f"p{i}", target=target))
        engine.branch("fork", "main", tenant_id=tenant)
        for i, target in enumerate(rex_targets):
            engine.add_relation(Relation(tenant_id=tenant, source="Rex", predicate=f"q{i}", target=target,
                                         source_evidence_cids=[cid], access_policy={"tenant": tenant},
                                         valid_from=T0), branch="fork")
        engine.merge("fork", "main", tenant_id=tenant)
        orders[type(engine).__name__] = [
            [h.metadata["target"] for h in engine.graph_ppr([seed], 8, tenant_id=tenant, branch=branch)
             if h.kind == "relation"]
            for seed, branch in (("pepper", "fork"), ("rex", "main"))]
    local = orders.pop("LocalMemoryEngine")
    assert local == [targets, rex_targets]
    assert orders == {name: local for name in orders}


def test_restatement_fold_respects_as_of_and_erasure(tmp_path):
    engine = LocalMemoryEngine()
    tenant = "t"
    first, second, old_id, _new_id, _ = _restated_store(engine, tenant)
    past = engine.graph_ppr(["pepper"], 8, as_of=T0 + timedelta(hours=1), tenant_id=tenant, branch="main")
    breed = next(h for h in past if h.kind == "relation" and h.metadata["predicate"] == "breed")
    assert breed.id == old_id and breed.provenance == [first]
    assert "restated_relation_ids" not in breed.metadata
    engine.forget(tenant, second)
    live = engine.graph_ppr(["pepper"], 8, tenant_id=tenant, branch="main")
    cited = {cid for h in live if h.kind == "relation" for cid in h.provenance}
    assert second not in cited and first in cited


def test_restatements_with_different_trust_stay_separate():
    engine = LocalMemoryEngine()
    tenant = "t"
    owner = engine.append_evidence(_evidence(tenant, "My dog Pepper is a beagle."))
    pasted = engine.append_evidence(_evidence(tenant, "Pepper is a beagle, says the forum.", trust_tier=2))
    engine.add_relation(_relation(tenant, owner))
    engine.add_relation(_relation(tenant, pasted, days=1))
    hits = engine.graph_ppr(
        ["pepper"], 8, tenant_id=tenant, branch="main", filt={"max_trust_tier": 2}
    )
    breed = [h for h in hits if h.kind == "relation" and h.metadata["predicate"] == "breed"]
    assert sorted(h.trust_tier for h in breed) == [0, 2]
    assert all("restated_relation_ids" not in h.metadata for h in breed)


def _hit(rid, cid, created, redacted=False):
    privacy = {"redacted_record": {"source": "[redacted]"}} if redacted else {}
    return Hit(
        id=rid, kind="relation", tenant_id="t", branch="main", text="Pepper breed beagle",
        score=0.5, channel="graph_ppr", provenance=[cid], trust_tier=0, sensitivity=0,
        metadata={"source": "Pepper", "predicate": "breed", "target": "beagle",
                  "created_at": created, "reality_class": "user_asserted",
                  "source_evidence_status": "source_evidence_visible",
                  "source_evidence_security": [{"cid": cid}], "privacy": privacy},
    )


def test_redacted_relations_never_fold_and_fold_is_order_free():
    assert restated_relation_fold_key(_hit("a", "c1", "2026-01-01", redacted=True), {}) is None
    a, b = _hit("a", "c1", "2026-01-01"), _hit("b", "c2", "2026-01-02")
    assert restated_relation_fold_key(a, {}) == restated_relation_fold_key(b, {})
    assert restated_relation_fold_key(a, {"tenant": "x"}) != restated_relation_fold_key(b, {})
    for merged in (fold_restated_relation_hit(a, b), fold_restated_relation_hit(b, a)):
        assert merged.id == "b" and merged.provenance == ["c2", "c1"]
        assert merged.metadata["restated_relation_ids"] == ["a"]
        assert [e["cid"] for e in merged.metadata["source_evidence_security"]] == ["c2", "c1"]


def test_graph_cache_key_is_versioned():
    import json
    from hashlib import sha256

    payload = json.dumps(["pepper"], sort_keys=True, separators=(",", ":")).encode()
    for version in (b"", b"graph_ppr:v2:"):  # both versions ranked raw masked endpoints
        assert graph_ppr_seed_hash({"pepper"}) != sha256(version + payload).hexdigest()


def _passage_engine(texts):
    from mnemosyne.policy import OperatingPolicy

    engine = LocalMemoryEngine(policy=OperatingPolicy(top_k=8))
    for text in texts:
        engine.append_evidence(Evidence(
            tenant_id="t", user_id="u", actor="user", source_type="doc", content=text,
            created_at=T0,
        ))
    return engine


DIRECT = [
    "Tavomi enjoys hiking in the mountains with friends on weekends.",
    "Tavomi recently adopted a small grey cat from the shelter downtown.",
    "Tavomi prefers green tea over coffee during long afternoon meetings.",
]


@pytest.mark.parametrize("neighbours", [12, 60])
def test_hub_answer_entity_does_not_push_direct_matches_out(neighbours):
    seed, answer = "Tavomi is managed by Rekuso.", "Rekuso lives in Bazaville."
    hub = [f"Resident{i:02d} lives in Bazaville." for i in range(neighbours)]
    engine = _passage_engine([seed, answer, *DIRECT, *hub])
    result = engine.retrieve("Which city does Tavomi's manager live in?", "t", record_access=False)
    texts = [h.text for h in result.hits[:8]]
    assert texts[:2] == [seed, answer]
    assert set(DIRECT) <= set(texts)
    assert result.explain["bridge_expansion"]["candidate_count"] <= 6


def test_hub_middle_entity_keeps_the_next_hop():
    chain = [
        "Kirova works at Belmacorp.",
        "Belmacorp is headquartered next to Zunari Tower.",
        "Zunari Tower was designed by architects from Polburg.",
    ]
    mentions = [f"Engineer{i:02d} works at Belmacorp as an engineer." for i in range(40)]
    engine = _passage_engine([*chain, *mentions])
    result = engine.retrieve(
        "Which architects designed the tower next to Kirova's company?", "t", record_access=False
    )
    assert chain[2] in [h.text for h in result.hits[:5]]


def test_hop2_entity_keeps_all_its_own_facts():
    seed, link = "Tavomi leads the Orchid project.", "Orchid is owned by the platform group."
    facts = [
        "Orchid ships its beta in March.",
        "Orchid budget was cut by ten percent.",
        "Orchid uses the shared staging cluster.",
        "Orchid review happens every Friday.",
    ]
    engine = _passage_engine([seed, link, *facts, *DIRECT])
    result = engine.retrieve("What happens with Tavomi's project?", "t", record_access=False)
    assert result.explain["bridge_expansion"]["applied"]
    assert set(facts) <= {h.text for h in result.hits}
